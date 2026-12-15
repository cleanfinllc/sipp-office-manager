"""The Review Queue's bulk bar, in a REAL browser.

Loads the real `dashboard.html` (rendered with Jinja) into headless Chromium,
serves a synthetic review queue from a route handler, and records every
`/api/ap/review-bulk` request. Asserts what the operator relies on:

  * "Dismiss all" acts on the rows the filters SHOW — never on a row a kind
    chip or the text box has hidden;
  * ticking rows narrows the bar to the ticked rows ("selected (N)");
  * requests are chunked to the server's per-action bound;
  * a row the server did not dismiss stays in the queue and is reported;
  * a possible invoice sent as a non-PDF sorts first and is left out of a bulk
    "dismiss all" unless ticked or filtered to by its own chip.

No server, no database, no network. On a host without Chromium's system
libraries, run it in the official image (see
tests/e2e/test_ap_refresh_active_view_browser.py for the command).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from jinja2 import Environment  # noqa: E402
from tests.support.browser import chromium  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "dashboard" / "templates" / "dashboard.html"
BASE = "http://dash.test"

_USER = {"id": 1, "email": "t@example.com", "display_name": "T",
         "roles": ["admin", "finance"], "portfolio_roles": {},
         "is_platform_admin": True, "is_api_key": False}


def _render() -> str:
    tpl = Environment(autoescape=False).from_string(TEMPLATE.read_text())
    return tpl.render(csrf_token=lambda: "x", current_user_json=json.dumps(_USER),
                      splash_ms=0)


def _queue():
    rows = []
    kinds = ["payment_notice"] * 120 + ["report"] * 6 + ["other"] * 4
    for i, kind in enumerate(kinds, start=1):
        rows.append({
            "id": i, "classification": kind,
            "attachment_filename": f"doc-{i}.pdf",
            "email_sender": "Ops <ops@fairhaven.example>" if i % 2 else "billing@acmepest.example",
            "email_subject": "Construction docs" if kind == "other" else f"Subject {i}",
            "error_message": f"reason {kind}", "days_in_review": 3,
        })
    return rows


class _Server:
    def __init__(self, page, refuse=frozenset(), extra=()):
        self.rows = _queue() + list(extra)
        self.bulk: list[dict] = []
        self.refuse = set(refuse)
        html = _render()

        def handler(route):
            url = route.request.url
            if url.rstrip("/") == BASE:
                return route.fulfill(status=200, content_type="text/html", body=html)
            path = url[len(BASE):].split("?")[0] if url.startswith(BASE) else ""
            if path == "/api/ap/review-queue":
                return route.fulfill(status=200, content_type="application/json",
                                     body=json.dumps(self.rows))
            if path == "/api/ap/review-bulk":
                body = json.loads(route.request.post_data or "{}")
                self.bulk.append(body)
                results = []
                for i in body["invoice_ids"]:
                    if i in self.refuse:
                        results.append({"id": i, "outcome": "refused", "error": "dup"})
                        continue
                    self.rows = [r for r in self.rows if r["id"] != i]
                    results.append({"id": i, "outcome": "fetched" if body["action"] == "promote"
                                    else "dismissed"})
                done = sum(r["outcome"] in ("fetched", "dismissed") for r in results)
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(
                    {"ok": True, "done": done, "failed": len(results) - done,
                     "results": results}))
            if url.startswith(BASE):
                return route.fulfill(status=200, content_type="application/json", body="{}")
            return route.fulfill(status=200, content_type="application/javascript", body="")

        page.route("**/*", handler)
        page.on("dialog", lambda d: d.accept())
        page.goto(BASE + "/")
        page.wait_for_function("typeof loadApReviewQueue === 'function'")
        page.evaluate("loadApReviewQueue()")
        page.wait_for_function("document.querySelectorAll('.ap-review-check').length > 0")

    def ids(self, action):
        return [i for b in self.bulk if b["action"] == action for i in b["invoice_ids"]]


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


def _text(page, el_id):
    return page.evaluate(f"document.getElementById('{el_id}').textContent")


def _click(page, selector):
    page.evaluate(f"document.querySelector({json.dumps(selector)}).click()")


def _shown_ids(page):
    return page.evaluate(
        "[...document.querySelectorAll('.ap-review-check')].map(c => +c.dataset.id)")


def _wait_idle(page):
    page.wait_for_function("!_apReviewBusy")
    page.wait_for_timeout(300)


def test_dismiss_all_acts_only_on_the_filtered_kind(page):
    s = _Server(page)
    assert _text(page, "ap-review-bulk-dismiss") == "✕ Dismiss all (130)"
    _click(page, '[data-kind="report"]')
    assert sorted(_shown_ids(page)) == list(range(121, 127))
    assert _text(page, "ap-review-bulk-dismiss") == "✕ Dismiss all (6)"

    _click(page, "#ap-review-bulk-dismiss")
    _wait_idle(page)
    assert sorted(s.ids("dismiss")) == list(range(121, 127)), "only the shown rows"
    assert not s.ids("promote")
    # The emptied kind falls back to All; nothing else was touched.
    page.wait_for_function("document.querySelectorAll('.ap-review-check').length === 124")


def test_text_filter_and_chunking(page):
    s = _Server(page)
    page.evaluate("""() => { const el = document.getElementById('ap-review-search');
      el.value = 'fairhaven'; el.dispatchEvent(new Event('input')); }""")
    shown = _shown_ids(page)
    assert shown and all(i % 2 for i in shown)
    _click(page, "#ap-review-bulk-dismiss")
    _wait_idle(page)
    assert sorted(s.ids("dismiss")) == sorted(shown)
    assert all(len(b["invoice_ids"]) <= 100 for b in s.bulk)
    assert len(s.bulk) == 1 + (len(shown) - 1) // 100


def test_ticked_rows_narrow_the_bar_and_promote_is_chunked_by_ten(page):
    s = _Server(page)
    _click(page, '[data-kind="other"]')
    _click(page, '.ap-review-check[data-id="127"]')
    _click(page, '.ap-review-check[data-id="129"]')
    assert _text(page, "ap-review-bulk-promote") == "✓ Promote selected (2)"
    _click(page, "#ap-review-bulk-promote")
    _wait_idle(page)
    assert s.bulk == [{"invoice_ids": [127, 129], "action": "promote"}]

    # Select-all over a larger kind: promote goes out ten at a time.
    s.bulk.clear()
    _click(page, '[data-kind="payment_notice"]')
    page.evaluate("reviewToggleAll(true)")
    assert _text(page, "ap-review-bulk-promote") == "✓ Promote selected (120)"
    _click(page, "#ap-review-bulk-promote")
    _wait_idle(page)
    assert len(s.bulk) == 12 and all(len(b["invoice_ids"]) == 10 for b in s.bulk)


def test_a_refused_row_stays_in_the_queue(page):
    s = _Server(page, refuse={122})
    _click(page, '[data-kind="report"]')
    _click(page, "#ap-review-bulk-promote")
    _wait_idle(page)
    page.wait_for_function("document.querySelectorAll('.ap-review-check').length === 1")
    assert _shown_ids(page) == [122]
    assert s.ids("promote") == list(range(121, 127))


_POSSIBLE = [{"id": 900, "classification": "non_pdf_invoice",
              "attachment_filename": "INV#4410 PINEHOLLOW.docx",
              "email_sender": "Fairhaven Electric <billing@fairhaven.example>",
              "email_subject": "Fairhaven Electric Invoice",
              "error_message": "Possible invoice, not a PDF (docx): filename looks like an invoice",
              "days_in_review": 1}]


def test_possible_invoice_sorts_first_and_survives_dismiss_all(page):
    s = _Server(page, extra=_POSSIBLE)
    assert _shown_ids(page)[0] == 900, "the possible invoice is the first row"
    assert page.evaluate("!!document.querySelector('.ap-review-invoice-badge')")
    # 131 rows shown, 130 in a dismiss-all; promote is unaffected.
    assert _text(page, "ap-review-bulk-dismiss") == "✕ Dismiss all (130)"
    assert _text(page, "ap-review-bulk-promote") == "✓ Promote all (131)"

    _click(page, "#ap-review-bulk-dismiss")
    _wait_idle(page)
    assert 900 not in s.ids("dismiss") and len(s.ids("dismiss")) == 130
    page.wait_for_function("document.querySelectorAll('.ap-review-check').length === 1")
    assert _shown_ids(page) == [900]


def test_possible_invoice_dismissed_by_tick_or_its_own_chip(page):
    s = _Server(page, extra=_POSSIBLE)
    _click(page, '[data-kind="non_pdf_invoice"]')
    assert _text(page, "ap-review-bulk-dismiss") == "✕ Dismiss all (1)"
    _click(page, '[data-kind=""]')
    _click(page, '.ap-review-check[data-id="900"]')
    assert _text(page, "ap-review-bulk-dismiss") == "✕ Dismiss selected (1)"
    _click(page, "#ap-review-bulk-dismiss")
    _wait_idle(page)
    assert s.ids("dismiss") == [900]
