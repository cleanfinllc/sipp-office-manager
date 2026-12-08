"""SunWest's statements form is three Angular ng-select widgets (measured
2026-10-20): <label for="select-xxx">Statement | In The Past | Account</label>,
the combobox input inside <ng-select appendto="body">, options in an
<ng-dropdown-panel> appended to <body> and rendered only while open. The
script's setters targeted the previous Select2 / hidden-<select> markup and
failed on all six accounts ("Period Select2 not found (0 containers)").

The fake page below models exactly the Playwright surface the ng-select path
uses, so a selector or call-shape change in the setters fails here.
"""
from __future__ import annotations

import re

import pytest


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_ng_select")


class _Clickable:
    def __init__(self, page, what):
        self.page, self.what = page, what

    def click(self, timeout=None):
        self.page.clicks.append(self.what)


class _Options:
    def __init__(self, page, texts):
        self.page, self.texts = page, texts

    def all_inner_texts(self):
        return list(self.texts)

    def nth(self, i):
        return _Clickable(self.page, ("option", self.texts[i]))


class _Panel:
    def __init__(self, page):
        self.page = page

    def wait_for(self, state=None, timeout=None):
        self.page.panel_waits += 1

    def locator(self, sel):
        assert sel == ".ng-option", sel
        return _Options(self.page, self.page.open_options)


class _NgSelect:
    def __init__(self, page, input_id):
        self.page, self.input_id = page, input_id

    @property
    def first(self):
        return self

    def count(self):
        return 1

    def element_handle(self):
        return ("handle", self.input_id)

    def locator(self, sel):
        assert sel == ".ng-select-container", sel
        page = self.page

        class _Container:
            def click(self, timeout=None):
                page.clicks.append(("open", page.widgets[self_input_id]["label"]))
                page.open_options = page.widgets[self_input_id]["options"]
        self_input_id = self.input_id
        return _Container()


class _Labels:
    def __init__(self, page, pattern):
        self.page = page
        self.matches = [(lab, iid) for iid, w in page.widgets.items() for lab in [w["label"]]
                        if pattern.search(lab)]

    def count(self):
        return len(self.matches)

    @property
    def first(self):
        return self

    def get_attribute(self, name):
        assert name == "for"
        return self.matches[0][1]


class _Keyboard:
    def __init__(self, page):
        self.page = page

    def press(self, key):
        self.page.clicks.append(("key", key))


class _NgPage:
    """widgets: {input_id: {"label": str, "options": [str]}}"""

    def __init__(self, widgets):
        self.widgets = widgets
        self.clicks, self.panel_waits, self.open_options = [], 0, []
        self.keyboard = _Keyboard(self)

    def locator(self, sel, has_text=None):
        if sel == "label":
            return _Labels(self, has_text if isinstance(has_text, re.Pattern) else re.compile(re.escape(has_text)))
        m = re.fullmatch(r"ng-select:has\(#([\w-]+)\)", sel)
        if m:
            return _NgSelect(self, m.group(1))
        if sel == "ng-dropdown-panel":
            page = self

            class _Panels:
                last = _Panel(page)
            return _Panels()
        raise AssertionError(f"unexpected selector {sel!r}")

    def wait_for_function(self, js, arg=None, timeout=None):
        return True

    def wait_for_timeout(self, ms):
        return None

    def evaluate(self, *a, **k):
        raise AssertionError("legacy <select> path must not run when ng-select is present")


def _page(statement=None, period=None, account=None):
    return _NgPage({
        "select-aaa": {"label": "Statement", "options": statement or ["Make a Selection", "Checking Account eStatements", "Savings eStatements"]},
        "select-bbb": {"label": "In The Past", "options": period or ["Make a Selection", "6 Months", "12 Months", "18 Months"]},
        "select-ccc": {"label": "Account", "options": account or ["Make a Selection", "BAYPORT POR... (*4848)", "LAKESIDE SD SOLA... (*4876)"]},
    })


def test_statement_type_is_chosen_from_the_ng_select(ds):
    page = _page()
    assert ds._sw_set_statement_type(page, "Checking Account eStatements") is True
    assert ("open", "Statement") in page.clicks
    assert ("option", "Checking Account eStatements") in page.clicks


def test_period_matches_the_number_of_months_whatever_the_casing(ds):
    page = _page()
    assert ds._sw_set_period(page, "18 months") is True
    assert ("option", "18 Months") in page.clicks


def test_account_is_chosen_by_its_last_four(ds):
    page = _page()
    assert ds._sw_set_account(page, "4848") is True
    assert ("option", "BAYPORT POR... (*4848)") in page.clicks
    assert not any(c[0] == "option" and "4876" in c[1] for c in page.clicks)


def test_an_account_that_is_not_offered_fails_loudly_and_names_the_options(ds, capsys):
    page = _page()
    assert ds._sw_set_account(page, "2457") is False
    out = capsys.readouterr().out
    assert "offered" in out and "*4848" in out and "*4876" in out, out
    assert ("key", "Escape") in page.clicks, "close the panel so the next widget can open"


def test_the_placeholder_is_never_picked(ds):
    assert ds._sw_pick_option(["Make a Selection", "Checking Account eStatements"], lambda t: True) == 1
    assert ds._sw_pick_option(["Make a Selection"], lambda t: True) is None


def test_the_legacy_select2_path_still_runs_when_no_ng_select_exists(ds, capsys):
    class _OldPage:
        def locator(self, sel, has_text=None):
            class _L:
                def count(self):
                    return 0
            return _L()

        def evaluate(self, *a, **k):
            return {"ok": False, "opts": []}
    assert ds._sw_set_period(_OldPage(), "18 months") is False
    assert "Select2" in capsys.readouterr().out
