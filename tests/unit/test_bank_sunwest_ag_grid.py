"""SunWest search results are an AG Grid (measured 2026-10-20): rows are
div[role="row"].ag-row, sorted ascending, ten per page, paged by the
[aria-label="Next Page"] button. The old <tr> scan saw zero rows and the old
"Next" link never existed, so the newest statement — on the last page — was
never reached ("search returned 0 results" for every account).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_ag_grid")


def test_row_scan_covers_ag_grid_rows_and_legacy_tr(ds):
    js = ds._SW_ROWS_JS
    assert 'div[role="row"].ag-row' in js and "'tr" in js
    # The regex must reach the browser with SINGLE backslashes.
    assert r"/\s+/g" in js and r"/\d{2}\/\d{2}\/\d{4}/" in js, js


def test_row_scan_js_runs_and_keeps_only_dated_rows(ds, tmp_path):
    script = tmp_path / "rows.js"
    script.write_text(
        "const f = " + ds._SW_ROWS_JS + ";\n"
        "const document = {querySelectorAll: () => ["
        "{innerText: '04/30/2025  CHECKING\\n (*3278)'}, {innerText: 'Statement Date'}, {innerText: '09/30/2026 x'}]};\n"
        "console.log(JSON.stringify(f()));\n")
    r = subprocess.run(["node", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == '["04/30/2025 CHECKING (*3278)","09/30/2026 x"]'


class _Ctl:
    """One pager control: present or not, enabled or not, visible or not."""

    def __init__(self, page, name, present=True, disabled=False, visible=True):
        self.page, self.name, self.present, self.disabled, self.visible = page, name, present, disabled, visible

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self.present else 0

    def is_visible(self, timeout=None):
        return self.visible

    def get_attribute(self, attr):
        if attr == "class":
            return "ag-button ag-paging-button" + (" ag-disabled" if self.disabled else "")
        return None

    def locator(self, sel):
        if sel == 'span[aria-disabled="true"]':
            return _Ctl(self.page, "span", present=self.disabled)
        if sel == "button":
            return _Ctl(self.page, f"{self.name}-button", present=not self.disabled)
        raise AssertionError(sel)

    def click(self, timeout=None):
        assert self.visible, "Playwright would refuse to click a hidden element"
        self.page.clicks.append(self.name)
        self.page.page_no += 1


class _GridPage:
    def __init__(self, footer=True, footer_last=False, ag_visible=False, ag_disabled=False):
        self.footer, self.footer_last, self.ag_visible, self.ag_disabled = footer, footer_last, ag_visible, ag_disabled
        self.clicks, self.page_no = [], 1

    def locator(self, sel):
        if sel == "#statementsTable_next":
            return _Ctl(self, "footer", present=self.footer, disabled=self.footer_last)
        if sel == '[aria-label="Next Page"]':
            return _Ctl(self, "ag", present=True, disabled=self.ag_disabled, visible=self.ag_visible)
        raise AssertionError(f"unexpected selector {sel!r}")

    def evaluate(self, js):
        return [f"page{self.page_no} 09/30/2026"]

    def get_by_role(self, *a, **k):
        class _L:
            def is_visible(self, timeout=None):
                return False
        return _L()


def test_next_page_clicks_the_visible_footer_button(ds):
    page = _GridPage()
    assert ds._sw_next_page(page) is True
    assert page.clicks == ["footer-button"]


def test_last_page_is_the_footer_span_without_a_click(ds):
    page = _GridPage(footer_last=True)
    assert ds._sw_next_page(page) is False
    assert page.clicks == []


def test_hidden_ag_grid_pager_is_never_clicked(ds):
    """The grid's own paging panel is ag-hidden on this portal; clicking it is
    what timed out on every account."""
    page = _GridPage(footer=False, ag_visible=False)
    assert ds._sw_next_page(page) is False      # falls through to the legacy link
    assert page.clicks == []


def test_visible_ag_grid_pager_is_used_when_there_is_no_footer(ds):
    page = _GridPage(footer=False, ag_visible=True)
    assert ds._sw_next_page(page) is True
    assert page.clicks == ["ag"]


def test_row_locator_uses_the_shared_selector():
    src = (ROOT / "modules" / "bank-downloader" / "scripts" / "download-statements.py").read_text(encoding="utf-8")
    assert "page.locator(_SW_ROW_SELECTOR).filter(has_text=matched_date)" in src
    assert not re.search(r'page\.locator\("tr"\)\.filter', src), "the <tr>-only row locator is the defect"
