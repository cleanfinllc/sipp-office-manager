"""
Playwright closed-loop dashboard UI tests — diagnostic mode.

Navigates all 7 dashboard tabs, captures console errors, failed API
responses, and rendered HTML for each tab. Prints findings to stdout
(-s flag) and writes tests/diagnostic_report.txt for post-run analysis.

Requirements:
  - Cloud SQL proxy must be running:  python scripts/cloud-sql-proxy.py start
  - Dashboard must be running on :5050 (python office_manager.py dashboard)

Run:
  pytest tests/test_dashboard_ui.py -v -s -m ui
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
import requests

from tests.target import current_target

ROOT_DIR   = Path(__file__).resolve().parent.parent
BASE_URL   = "http://localhost:5050"
SHOTS_DIR  = Path(__file__).parent / "screenshots"
REPORT_PATH = Path(__file__).parent / "diagnostic_report.txt"

SHOTS_DIR.mkdir(exist_ok=True)

# DUAL-TARGET: this suite structurally requires a LOCAL dashboard process
# (starts one via subprocess if :5050 isn't already up) — there is no cloud
# equivalent to fall back to, unlike a bucket-B suite that just needs a
# reachable URL. N/A classification (tests/TARGET_MATRIX.md), same pattern as
# financial_writes_local_only(): an unconditional cloud skip, not a
# reachability check. Missing this guard caused 7 setup errors ("Dashboard did
# not start within 20 s — is Cloud SQL proxy running?") in the 2026-08-22 S1
# cloud stress run — the dashboard it was trying to start doesn't run in that
# environment at all.
pytestmark = pytest.mark.skipif(
    current_target() == "cloud",
    reason="tests/test_dashboard_ui.py starts a LOCAL dashboard subprocess — "
           "no cloud equivalent; local-only by design, see tests/TARGET_MATRIX.md",
)


# ── Server fixture ─────────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def dashboard_server():
    """Yield base URL. Reuses existing server on :5050 or starts one."""
    alive = False
    try:
        r = requests.get(f"{BASE_URL}/health", timeout=3)
        alive = r.status_code == 200
    except Exception:
        pass

    if alive:
        yield BASE_URL
        return

    proc = subprocess.Popen(
        [sys.executable, "office_manager.py", "dashboard"],
        cwd=str(ROOT_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(20):
        time.sleep(1)
        try:
            r = requests.get(f"{BASE_URL}/health", timeout=2)
            if r.status_code == 200:
                break
        except Exception:
            pass
    else:
        proc.terminate()
        pytest.fail("Dashboard did not start within 20 s — is Cloud SQL proxy running?")

    yield BASE_URL
    proc.terminate()
    proc.wait()


# ── Diagnostics collector ──────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def diagnostics():
    """Accumulate per-tab findings; write report on teardown."""
    findings: dict[str, dict] = {}
    yield findings
    # Write report
    lines = ["SIPP Dashboard Diagnostic Report", "=" * 60, ""]
    for tab, data in findings.items():
        lines.append(f"=== TAB: {tab} ===")
        errs = data.get("console_errors", [])
        lines.append(f"Console errors ({len(errs)}):")
        for e in errs:
            lines.append(f"  {e}")
        fails = data.get("failed_responses", [])
        lines.append(f"Failed responses ({len(fails)}):")
        for f in fails:
            lines.append(f"  {f}")
        html = data.get("html", "")
        lines.append(f"HTML snippet ({len(html)} chars):")
        lines.append(textwrap.indent(html[:3000], "  "))
        lines.append("")

    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[diagnostics] Report written -> {REPORT_PATH}")


# ── Browser + page fixtures ────────────────────────────────────────────────────

# NOTE: this file used to define its own session `browser` fixture that opened a
# second `sync_playwright()` context. pytest-playwright keeps its driver's
# asyncio loop alive for the whole session, so once any pytest-playwright suite
# (tests/e2e) had run, every test here died with "Playwright Sync API inside the
# asyncio loop" — 7 errors in a whole-suite run, none when run alone. Building on
# the plugin's own `browser` fixture removes the conflict, and runs headless by
# default instead of headed with slow_mo=600.
@pytest.fixture
def page(browser, dashboard_server):
    ctx = browser.new_context()
    pg = ctx.new_page()

    pg._console_errors: list[str] = []
    pg._failed_responses: list[str] = []

    pg.on("console", lambda msg: pg._console_errors.append(f"{msg.type}: {msg.text}")
          if msg.type in ("error", "warning") else None)
    pg.on("response", lambda r: pg._failed_responses.append(f"{r.status} {r.url}")
          if r.status >= 400 else None)
    pg._all_api_responses: list[str] = []
    pg.on("response", lambda r: pg._all_api_responses.append(f"{r.status} {r.url}")
          if "/api/" in r.url else None)

    yield pg
    ctx.close()


# ── Helpers ────────────────────────────────────────────────────────────────────

def _safe(text: str, limit: int = 1200) -> str:
    """ASCII-safe truncation for cp1252 Windows terminals."""
    return text[:limit].encode("ascii", errors="replace").decode("ascii")


def _navigate_and_idle(page, url: str, timeout: int = 30_000):
    page.goto(url)
    page.wait_for_load_state("networkidle", timeout=timeout)


def _switch_tab(page, tab_name: str, idle_timeout: int = 15_000):
    page.click(f'[data-tab="{tab_name}"]')
    page.wait_for_load_state("networkidle", timeout=idle_timeout)


def _switch_ap_subtab(page, subtab_name: str, idle_timeout: int = 20_000):
    """Navigate to AP Tools main tab then activate the named sub-tab.

    A bare click silently no-ops when the control is covered or not yet bound,
    and switchApSubTab() is what actually triggers the panel's loader — so the
    panel stays on "Loading…" and every later assertion runs against stale
    content. (Same defect already fixed in the Puppeteer clickTab helper.)
    Confirm the sub-tab activated; fall back to calling the page's own handler.
    """
    page.click('[data-tab="ap-tools"]')
    page.wait_for_load_state("networkidle", timeout=idle_timeout)
    page.click(f'[data-ap-sub="{subtab_name}"]')
    # Locator selector, NOT wait_for_function: the dashboard's CSP forbids
    # 'unsafe-eval', so a string predicate raises EvalError in the page.
    page.locator(f'[data-ap-sub="{subtab_name}"].active').wait_for(timeout=10_000)
    page.wait_for_load_state("networkidle", timeout=idle_timeout)


def _wait_until_settled(page, selector: str, timeout_ms: int = 30_000):
    """Block until `selector` leaves its "Loading…" state, or fail loudly.

    Polls from Python via locator APIs on purpose. The dashboard sets a CSP
    without 'unsafe-eval', so `page.wait_for_function("<js string>")` raises
    EvalError inside the page — the pre-existing calls hid that behind
    `except: pass`, which turned every wait into a no-op and left the tests
    sampling mid-fetch. A panel whose loader was re-invoked resets to
    "Loading…", which is how test_07_inbox_triage flaked ~1 run in 4 with zero
    console errors and zero failed responses.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    last = ""
    while time.monotonic() < deadline:
        if page.locator(f"{selector} details").count() > 0:
            return
        try:
            last = page.locator(selector).inner_text(timeout=5_000)
        except Exception:
            last = ""
        if last and "Loading" not in last:
            return
        page.wait_for_timeout(250)
    raise AssertionError(
        f"{selector} never left its loading state within {timeout_ms}ms. "
        f"Last content: {last[:300]!r}"
    )


def _collect(page, tab_name: str, selector: str, diagnostics: dict,
             wait_not_loading: bool = True) -> str:
    """Wait for selector, optionally wait for 'Loading' to clear, capture diagnostics."""
    try:
        page.wait_for_selector(selector, timeout=10_000)
    except Exception:
        pass

    if wait_not_loading:
        # CSP-safe poll (see _wait_until_settled). The previous
        # wait_for_function string was blocked by the page CSP on every call and
        # swallowed, so this wait never actually waited.
        try:
            _wait_until_settled(page, selector, timeout_ms=8_000)
        except AssertionError:
            pass  # diagnostics still capture whatever state it reached

    html = ""
    try:
        html = page.locator(selector).first.inner_html()
    except Exception as e:
        html = f"[selector error: {e}]"

    page.screenshot(path=str(SHOTS_DIR / f"{tab_name}.png"))

    entry = {
        "console_errors": list(page._console_errors),
        "failed_responses": list(page._failed_responses),
        "api_responses": list(page._all_api_responses),
        "html": html,
    }
    diagnostics[tab_name] = entry

    print(f"\n{'='*60}")
    print(f"TAB: {tab_name}")
    print(f"Console errors: {entry['console_errors'] or 'none'}")
    print(f"Failed responses (4xx/5xx): {entry['failed_responses'] or 'none'}")
    print(f"API responses seen: {entry['api_responses'] or 'none'}")
    print(f"HTML ({len(html)} chars): {_safe(html)}")
    print(f"Screenshot -> tests/screenshots/{tab_name}.png")

    return html


# ── Tests ─────────────────────────────────────────────────────────────────────

@pytest.mark.ui
class TestDashboardUI:
    """Closed-loop Playwright walkthrough: all 7 dashboard tabs, diagnostic mode."""

    def test_01_overview(self, page, dashboard_server, diagnostics):
        """Overview: agent cards + run history table must render."""
        _navigate_and_idle(page, dashboard_server)
        html = _collect(page, "overview", "#tab-overview", diagnostics)

        agents_html = ""
        try:
            agents_html = page.locator("#agent-grid").inner_html()
        except Exception:
            pass
        diagnostics["overview"]["agents_grid_html"] = agents_html
        print(f"  agent-grid HTML ({len(agents_html)} chars): {_safe(agents_html, 600)}")

        assert "Error:" not in html, f"Overview shows JS error:\n{_safe(html, 500)}"
        assert len(agents_html) > 50, (
            f"#agent-grid appears empty ({len(agents_html)} chars). "
            f"Console errors: {page._console_errors}. "
            f"API responses seen: {page._all_api_responses}"
        )
        rows = page.locator("#runs-table tr").count()
        assert rows >= 1, "#runs-table has no rows"

    def test_02_om_console(self, page, dashboard_server, diagnostics):
        """O&M Console: incident table loads without error."""
        _navigate_and_idle(page, dashboard_server)
        _switch_tab(page, "om-console")
        html = _collect(page, "om-console", "#om-incidents-table", diagnostics)

        assert "Error:" not in html, f"O&M Console shows error:\n{html[:500]}"

    def test_03_ap_invoices(self, page, dashboard_server, diagnostics):
        """AP Invoices: Gmail-fetched invoices render; _Review rows have Reclassify."""
        _navigate_and_idle(page, dashboard_server)
        _switch_ap_subtab(page, "ap-invoices")
        html = _collect(page, "ap-tools", "#ap-invoices-table", diagnostics)

        assert "Error:" not in html, f"AP Invoices shows error:\n{html[:500]}"
        rows = page.locator("#ap-invoices-table tr").count()
        assert rows >= 1, "AP Invoices table has no rows"

        review_cells = page.locator("td:has-text('_Review')").count()
        if review_cells > 0:
            reclass_btns = page.locator("button:has-text('Reclassify')").count()
            assert reclass_btns > 0, f"{review_cells} _Review rows found but no Reclassify button"

    def test_04_inverter_matrix(self, page, dashboard_server, diagnostics):
        """Inverter Matrix: loads content without a stuck spinner."""
        _navigate_and_idle(page, dashboard_server)
        _switch_tab(page, "inverters", idle_timeout=20_000)
        html = _collect(page, "inverters", "#tab-inverters", diagnostics)

        assert "Error:" not in html, f"Inverter Matrix shows error:\n{html[:500]}"
        assert len(html.strip()) > 20, "Inverter Matrix appears empty"

    def test_05_entity_calendar(self, page, dashboard_server, diagnostics):
        """Entity Calendar: renders calendar content."""
        _navigate_and_idle(page, dashboard_server)
        _switch_tab(page, "entity-calendar")
        html = _collect(page, "entity-calendar", "#tab-entity-calendar", diagnostics)

        assert "Error:" not in html, f"Entity Calendar shows error:\n{html[:500]}"

    def test_06_infra_check(self, page, dashboard_server, diagnostics):
        """Infra Check: status items load."""
        _navigate_and_idle(page, dashboard_server)
        _switch_tab(page, "infra-check")
        html = _collect(page, "infra-check", "#tab-infra-check", diagnostics)

        assert "Error:" not in html, f"Infra Check shows error:\n{html[:500]}"
        assert len(html.strip()) > 10, "Infra Check appears empty"

    def test_07_inbox_triage(self, page, dashboard_server, diagnostics):
        """Inbox Triage: accordion renders; email-review simulation.

        Steps:
        1. Open tab → accordion vendor groups load
        2. Expand _Review group → Promote + Dismiss buttons present
        3. Click Bulk Suggest Vendors → vendor names populate
        """
        _navigate_and_idle(page, dashboard_server)
        _switch_ap_subtab(page, "inbox-triage")

        # 90s, not the 30s default: /api/ap/inbox-triage reconciles the Drive
        # inbox against the DB over the network and takes ~43s on a cold cache.
        # The result is cached for _TRIAGE_CACHE_TTL (300s) and invalidated by
        # every mutating AP action, so this test sees a warm cache when run
        # alone and a cold one in a whole-suite run — where the AP integration
        # tests and tests/test_api_endpoints.py dismiss invoices first. That is
        # the residual half of this test's documented ~1-in-4 flake.
        _wait_until_settled(page, "#triage-accordion", timeout_ms=90_000)

        html = _collect(page, "inbox-triage", "#triage-accordion", diagnostics)
        assert "Error:" not in html, f"Inbox Triage shows error:\n{html[:500]}"

        groups = page.locator("#triage-accordion details").count()
        if groups == 0:
            assert "Loading" not in html, "Inbox Triage stuck loading"
            return

        # _Review group: expand and check buttons
        review = page.locator("#triage-accordion summary:has-text('_Review')")
        if review.count() > 0:
            review.first.click()
            time.sleep(0.4)
            # Match the markup, and scope to the accordion. The dismiss control
            # renders as a bare "✕" with the word only in its title attribute
            # (dashboard.html: reviewReclassify(...,'dismiss')), which
            # :has-text('Dismiss') cannot match — it reads text content, not
            # attributes. That assertion could never pass; it went unnoticed
            # because the test failed earlier, stuck on "Loading…". `dismiss-btn`
            # is also used by the AP table and the user admin list, hence the
            # #triage-accordion scope.
            assert page.locator("#triage-accordion button:has-text('Promote')").count() > 0, \
                "_Review group open but no Promote buttons"
            assert page.locator("#triage-accordion button.dismiss-btn").count() > 0, \
                "_Review group open but no Dismiss buttons"

        # Bulk Suggest — simulates AI vendor identification for all inbox PDFs
        bulk = page.locator("button:has-text('Bulk Suggest Vendors')")
        if bulk.count() > 0:
            bulk.first.click()
            page.wait_for_load_state("networkidle", timeout=30_000)
            _wait_until_settled(page, "#triage-accordion")
            after_html = page.locator("#triage-accordion").inner_html()
            assert "Error:" not in after_html, \
                f"Bulk Suggest returned error:\n{after_html[:500]}"
