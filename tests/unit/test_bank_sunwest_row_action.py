"""SunWest results: the row with the date has no button — AG Grid renders the
pinned actions column in a parallel row with the same row-index (measured
2026-10-20: every center row 0 buttons, every pinned-right row 1). The old
"last button in the matched row" rule resolved to nothing and
scroll_into_view timed out on all six accounts. A document modal left open
intercepts the next account's clicks and must be dismissed first.
"""
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_row_action")


class _Loc:
    def __init__(self, page, name, n=1, visible=True):
        self.page, self.name, self.n, self.visible = page, name, n, visible

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def count(self):
        return self.n

    def is_visible(self, timeout=None):
        return self.visible

    def click(self, timeout=None):
        self.page.clicks.append(self.name)

    def locator(self, sel):
        return _Loc(self.page, f"{self.name}>{sel}", n=0)


class _Row:
    def __init__(self, row_index):
        self.row_index = row_index

    def get_attribute(self, name):
        return self.row_index if name == "row-index" else None

    def locator(self, sel):
        return _Loc(None, "legacy-last-button")


class _Page:
    def __init__(self, pinned_has_view_button=True, modal_open=False, modal_close=True):
        self.pinned, self.modal_open, self.modal_close = pinned_has_view_button, modal_open, modal_close
        self.clicks, self.keys = [], []
        page = self

        class _KB:
            def press(self, k):
                page.keys.append(k)
        self.keyboard = _KB()

    def locator(self, sel):
        if 'button[aria-label="View Document"]' in sel and "row-index" in sel:
            return _Loc(self, "pinned-view-document", n=1 if self.pinned else 0)
        if sel.endswith(" button") and "row-index" in sel:
            return _Loc(self, "pinned-any-button", n=1)
        if sel == "app-obs-modal-dialog .modal-body":
            return _Loc(self, "modal-body", n=1 if self.modal_open else 0, visible=self.modal_open)
        if sel.startswith("app-obs-modal-dialog button") or sel == "app-obs-modal-dialog .close":
            return _Loc(self, "modal-close", n=1 if self.modal_close else 0)
        raise AssertionError(f"unexpected selector {sel!r}")


def test_action_button_is_taken_from_the_pinned_row_with_the_same_row_index(ds):
    page = _Page()
    btn = ds._sw_row_action_button(page, _Row("7"))
    assert btn.name == "pinned-view-document"


def test_falls_back_to_any_button_in_the_pinned_row_then_to_the_legacy_rule(ds):
    assert ds._sw_row_action_button(_Page(pinned_has_view_button=False), _Row("3")).name == "pinned-any-button"
    assert ds._sw_row_action_button(_Page(), _Row(None)).name == "legacy-last-button"


def test_an_open_document_modal_is_closed_before_the_next_account(ds, capsys):
    page = _Page(modal_open=True)
    assert ds._sw_dismiss_open_modal(page) is True
    assert page.clicks == ["modal-close"]
    assert "closed a document modal" in capsys.readouterr().out


def test_no_modal_means_nothing_is_touched(ds):
    page = _Page(modal_open=False)
    assert ds._sw_dismiss_open_modal(page) is False
    assert page.clicks == [] and page.keys == []


def test_modal_without_a_close_button_gets_escape(ds):
    page = _Page(modal_open=True, modal_close=False)
    assert ds._sw_dismiss_open_modal(page) is True
    assert page.keys == ["Escape"]


def test_download_routine_uses_the_row_helper():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "modules" / "bank-downloader" / "scripts"
           / "download-statements.py").read_text(encoding="utf-8")
    assert "row_btn = _sw_row_action_button(page, row_loc.first)" in src
    assert '''row_loc.first.locator("button, [role='button'], a[href]").last''' not in src
