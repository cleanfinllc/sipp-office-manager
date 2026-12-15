"""Part B in a REAL browser — the top-bar ↻ Refresh reloads the visible view.

`tests/unit/test_ap_refresh_active_view.py` pins the wiring at the source only.
This loads the real `dashboard.html` (rendered with Jinja, every `/api/*` call
intercepted and recorded) into headless Chromium and asserts behaviour:

  * for EVERY sub-tab button on every page, the API calls ↻ Refresh issues
    include the calls that opening that sub-tab issued — derived by clicking
    the button, never restated;
  * "✓ Refreshed" is not shown before the visible view's data has arrived
    (plan Part B item 6);
  * a ↻ Refresh during an in-flight AP fetch poll does not wipe the fetch's
    status line (plan Part B item 5).

No server, no database, no network: the page is served from a route handler.

On a host without Chromium's system libraries (libnspr4 etc.) run it in the
official image:

    docker run --rm -v "$PWD":/repo:ro -w /repo \\
      mcr.microsoft.com/playwright/python:v1.63.0-noble bash -c \\
      "pip install -q --break-system-packages pytest jinja2 playwright==1.63.0 && \\
       python -m pytest tests/e2e/test_ap_refresh_active_view_browser.py \\
       -p no:cacheprovider --noconftest -o addopts=''"

Two defects this file found on PR #173 as merged are fixed and guarded here:
Storage's four sub-tabs reloaded nothing, and "✓ Refreshed" showed ~2 s
before the view's data arrived.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from jinja2 import Environment  # noqa: E402
from tests.support.browser import chromium  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "dashboard" / "templates" / "dashboard.html"
BASE = "http://dash.test"

_USER = {"id": 1, "email": "t@example.com", "display_name": "T",
         "roles": ["admin", "finance", "field_ops", "analyst"],
         "portfolio_roles": {}, "is_platform_admin": True, "is_api_key": False}

# Endpoints the header reload (loadAll) owns. Measured, not assumed: see
# `header_calls` below; this set only names what is ignored in the diff.


def _render() -> str:
    env = Environment(autoescape=False)
    tpl = env.from_string(TEMPLATE.read_text())
    return tpl.render(csrf_token=lambda: "x", current_user_json=json.dumps(_USER),
                      splash_ms=0)


class _Harness:
    def __init__(self, page, delays=None):
        self.page = page
        self.calls: list[tuple[float, str]] = []
        self.responses: list[tuple[float, str]] = []
        self.delays = delays or {}
        html = _render()

        def handler(route):
            url = route.request.url
            if url.rstrip("/") == BASE:
                return route.fulfill(status=200, content_type="text/html", body=html)
            if url.startswith(BASE + "/api/") or url.startswith(BASE + "/health"):
                path = url[len(BASE):].split("?")[0]
                self.calls.append((time.monotonic(), path))
                d = self.delays.get(path)
                if d:
                    time.sleep(d)
                self.responses.append((time.monotonic(), path))
                return route.fulfill(status=200, content_type="application/json", body="{}")
            if url.startswith(BASE):
                return route.fulfill(status=200, content_type="application/json", body="{}")
            # CDN scripts/fonts: empty bodies — the page must not need the network.
            return route.fulfill(status=200, content_type="application/javascript", body="")

        page.route("**/*", handler)
        page.on("pageerror", lambda e: None)
        page.goto(BASE + "/")
        page.wait_for_function("typeof refreshFromButton === 'function'")

    def settle(self, secs=0.6):
        self.page.wait_for_timeout(int(secs * 1000))

    def paths_since(self, n):
        return {p for _t, p in self.calls[n:]}


@pytest.fixture(scope="module")
def browser(request):
    with chromium(request) as b:
        yield b


@pytest.fixture()
def page(browser):
    ctx = browser.new_context()
    pg = ctx.new_page()
    yield pg
    ctx.close()


def _sub_buttons(page):
    """[(tab, attr, value)] for every data-*-sub button, derived from the DOM."""
    return page.evaluate("""() => {
      const out = [];
      document.querySelectorAll('[id^="tab-"]').forEach(tab => {
        const name = tab.id.slice(4);
        tab.querySelectorAll('button').forEach(b => {
          for (const a of b.getAttributeNames()) {
            const m = a.match(/^data-([a-z]+)-sub$/);
            if (m) out.push([name, a, b.getAttribute(a)]);
          }
        });
      });
      return out;
    }""")


def test_refresh_reloads_the_visible_sub_tab_on_every_page(page):
    h = _Harness(page)
    h.settle(1.0)

    # What the header reload alone fetches — subtracted from both sides.
    n = len(h.calls)
    page.evaluate("loadAll()")
    h.settle()
    header = h.paths_since(n)
    assert header, "loadAll issued no requests — the harness is not intercepting"

    buttons = _sub_buttons(page)
    assert len(buttons) >= 30, f"derived only {len(buttons)} sub-tab buttons"

    wrong = []
    for tab, attr, value in buttons:
        page.evaluate(f"switchTab({json.dumps(tab)})")
        h.settle(0.3)
        n = len(h.calls)
        page.click(f'#tab-{tab} button[{attr}="{value}"]')
        h.settle(0.4)
        opened = h.paths_since(n) - header
        if not opened:
            continue  # a purely client-side sub-tab: nothing to reload
        n = len(h.calls)
        page.evaluate("refreshFromButton(document.querySelector('.refresh-btn'))")
        h.settle(0.6)
        refreshed = h.paths_since(n) - header
        if not opened <= refreshed:
            wrong.append(f"{tab}/{value}: opened {sorted(opened)} but Refresh "
                         f"fetched {sorted(refreshed)}")
        # let the 1.5 s "✓ Refreshed" reset finish so the next click is clean
        page.wait_for_function("!document.querySelector('.refresh-btn').disabled",
                               timeout=5000)
    assert not wrong, "Refresh reloaded the wrong view:\n" + "\n".join(wrong)


def test_refresh_reloads_what_switch_tab_loaded_on_every_page(page):
    """The default view of each page: whatever switchTab(tab) fetched on open,
    ↻ Refresh must fetch again. Derived from switchTab's own behaviour."""
    h = _Harness(page)
    h.settle(1.0)
    n = len(h.calls)
    page.evaluate("loadAll()")
    h.settle()
    header = h.paths_since(n)
    tabs = page.evaluate(
        "() => Array.from(document.querySelectorAll('[id^=\"tab-\"]')).map(t => t.id.slice(4))")
    wrong = []
    for tab in tabs:
        page.evaluate("switchTab('overview')")
        h.settle(0.3)
        n = len(h.calls)
        page.evaluate(f"switchTab({json.dumps(tab)})")
        h.settle(0.5)
        opened = h.paths_since(n) - header
        if not opened:
            continue
        n = len(h.calls)
        page.evaluate("refreshFromButton(document.querySelector('.refresh-btn'))")
        h.settle(0.6)
        refreshed = h.paths_since(n) - header
        if not opened <= refreshed:
            wrong.append(f"{tab}: opened {sorted(opened)} but Refresh fetched {sorted(refreshed)}")
        page.wait_for_function("!document.querySelector('.refresh-btn').disabled", timeout=5000)
    assert not wrong, "Refresh did not reload the page it is on:\n" + "\n".join(wrong)


def test_tick_is_not_shown_before_the_view_data_arrives(page):
    """Timing is measured INSIDE the page: the view call is delayed in JS and
    both events are stamped with performance.now()."""
    h = _Harness(page)
    h.settle(1.0)
    page.evaluate("switchTab('ap-tools')")
    h.settle(0.6)
    page.evaluate("""() => {
      window._t = {};
      const real = window.fetch;
      window.fetch = async (url, opts) => {
        const r = await real(url, opts);
        if (String(url).includes('/api/ap/invoices')) {
          await new Promise(res => setTimeout(res, 2000));
          window._t.viewData = performance.now();
        }
        return r;
      };
      const btn = document.querySelector('.refresh-btn');
      new MutationObserver(() => {
        if (btn.textContent.includes('Refreshed') && !window._t.tick) window._t.tick = performance.now();
      }).observe(btn, {childList: true, characterData: true, subtree: true});
      refreshFromButton(btn);
    }""")
    h.settle(4.0)
    t = page.evaluate("window._t")
    assert "tick" in t and "viewData" in t, t
    assert t["tick"] >= t["viewData"], (
        f"'✓ Refreshed' appeared {(t['viewData'] - t['tick']) / 1000:.2f}s BEFORE the "
        "visible view's data arrived — plan Part B item 6 says the tick waits for both"
    )


@pytest.mark.parametrize("sub", ["ap-invoices", "inbox-triage"])
def test_refresh_during_an_ap_fetch_keeps_the_fetch_status(page, sub):
    h = _Harness(page)
    h.settle(1.0)
    page.evaluate("switchTab('ap-tools')")
    h.settle(0.6)
    page.evaluate(f"switchApSubTab({json.dumps(sub)})")
    h.settle(0.6)
    # Simulate the state startApMailFetch leaves while its poll is running.
    page.evaluate("""() => {
      _apFetchPoll = setInterval(() => {}, 1e6);
      _apFetchStatus('Fetching… 2 new so far', '');
    }""")
    before = page.evaluate("""() => ({
      shown: document.getElementById('ap-action-summary').style.display,
      text: document.getElementById('ap-summary-text').textContent,
      triage: (document.getElementById('triage-fetch-status') || {}).textContent })""")
    assert "Fetching" in before["text"]
    page.evaluate("refreshFromButton(document.querySelector('.refresh-btn'))")
    h.settle(1.0)
    after = page.evaluate("""() => ({
      shown: document.getElementById('ap-action-summary').style.display,
      text: document.getElementById('ap-summary-text').textContent,
      triage: (document.getElementById('triage-fetch-status') || {}).textContent,
      fetchBtnDisabled: Array.from(document.querySelectorAll('.ap-fetch-mail-btn')).every(b => b.disabled) })""")
    assert after["shown"] != "none" and "Fetching" in after["text"] and after["triage"] == before["triage"], (
        f"a mid-fetch ↻ Refresh changed the fetch status line: {before} -> {after}"
    )
