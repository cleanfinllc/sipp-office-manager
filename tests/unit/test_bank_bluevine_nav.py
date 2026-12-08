"""Bluevine: the sidebar link is "Documents" (href /dashboard/documents/), the
Banking Statements card must be POLLED for (a cold route load re-bootstraps
the SPA), the year is a Vuetify v-select, and a month is a "<Month> <Year>"
statement-download link.

Measured 2026-10-21 with an attended probe of the live portal
(scratchpad logs/bluevine-probe): the card is visible 0.0 s after a sidebar
click; the statements page has two ``div[role=button][aria-haspopup=listbox]``
slots (Account, Year), year options are ``role=option`` 2023…2026, and each
month is ``span.h-link[data-qa*=statement-download]`` reading e.g.
"September 2026". The 2026-05 codegen's ``button name="Year"`` matched nothing.
"""
from __future__ import annotations

import re

import pytest


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_bluevine_nav")


@pytest.fixture(autouse=True)
def _fast_deadline(ds, monkeypatch):
    monkeypatch.setattr(ds, "_BV_NAV_DEADLINE_S", 0.3)


class _Loc:
    def __init__(self, page, label, items):
        self.page, self.label, self.items = page, label, items

    @property
    def first(self):
        return _Loc(self.page, self.label, self.items[:1])

    def count(self):
        return len(self.items)

    def is_visible(self):
        return bool(self.items) and self.items[0]["visible"]

    def wait_for(self, state="visible", timeout=None):
        if not self.is_visible():
            raise TimeoutError(f"Locator.wait_for: Timeout {timeout}ms exceeded ({self.label})")

    def inner_text(self):
        return self.items[0]["text"] if self.items else ""

    def filter(self, has_text=None):
        if has_text is None:
            return self
        if hasattr(has_text, "search"):
            keep = [i for i in self.items if has_text.search(i["text"])]
        else:
            keep = [i for i in self.items if has_text in i["text"]]
        return _Loc(self.page, f"{self.label}~{has_text}", keep)

    def click(self, timeout=None):
        if not self.items:
            raise TimeoutError(f"Locator.click: nothing matched ({self.label})")
        self.page.clicked.append(self.items[0]["text"] or self.label)
        self.page.on_click(self.items[0])


class _Page:
    """``elements``: {locator-key: [ {text, visible}, … ]}. Keys are the
    strings the helpers build (``css:<selector>``, ``role:<role>:<name>``,
    ``text:<text>``)."""

    def __init__(self, elements, url="https://app.bluevine.com/dashboard/home"):
        self.elements, self.url = elements, url
        self.clicked, self.gotos, self.waits = [], [], 0
        self.hooks = []

    def _loc(self, key):
        return _Loc(self, key, list(self.elements.get(key, [])))

    def get_by_role(self, role, name=None, exact=False):
        n = name.pattern if hasattr(name, "pattern") else name
        return self._loc(f"role:{role}:{n}")

    def get_by_text(self, text, exact=False):
        return self._loc(f"text:{text}")

    def locator(self, css):
        return self._loc(f"css:{css}")

    def goto(self, url):
        self.gotos.append(url)

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        self.waits += 1

    def on_click(self, item):
        for hook in self.hooks:
            hook(self, item)


LOGIN = "https://app.bluevine.com/login/login"
VIS = {"visible": True}


def _el(text, visible=True):
    return {"text": text, "visible": visible}


# ── navigation ───────────────────────────────────────────────────────────────

def test_sidebar_href_then_banking_statements_card(ds):
    page = _Page({
        'css:a[href="/dashboard/documents/"]': [_el("Documents")],
        'css:[data-test-id="statements.bank"]': [_el("Banking Statements")],
    })
    assert ds._bv_goto_statements(page, LOGIN) == "statements"
    assert page.clicked == ["Documents", "Banking Statements"]
    assert page.gotos == []


def test_card_that_appears_late_is_still_found(ds):
    """The 2026-10-21 failure: the card renders after the first look."""
    page = _Page({'css:a[href="/dashboard/documents/"]': [_el("Documents")]})
    def _render_later(pg, item):
        if item["text"] == "Documents":
            pg.pending = 2
    page.hooks.append(_render_later)
    orig = page.wait_for_timeout
    def _tick(ms):
        orig(ms)
        if getattr(page, "pending", 0):
            page.pending -= 1
            if page.pending == 0:
                page.elements['css:[data-test-id="statements.bank"]'] = [_el("Banking Statements")]
    page.wait_for_timeout = _tick
    assert ds._bv_goto_statements(page, LOGIN) == "statements"
    assert page.clicked[-1] == "Banking Statements"
    assert page.waits >= 2


def test_route_is_the_fallback_when_no_sidebar_link_appears(ds):
    page = _Page({'text:Banking Statements': [_el("Banking Statements")]})
    assert ds._bv_goto_statements(page, LOGIN) == "statements"
    assert page.gotos == ["https://app.bluevine.com/dashboard/documents/"]


def test_second_hop_failure_names_the_documents_page(ds):
    page = _Page({'css:a[href="/dashboard/documents/"]': [_el("Documents")]})
    with pytest.raises(RuntimeError) as ei:
        ds._bv_goto_statements(page, LOGIN)
    assert getattr(ei.value, "hop", None) == "statements"
    assert "statements.bank" in str(ei.value)


def test_a_page_that_refuses_locators_aborts_at_once_not_after_the_deadline(ds, monkeypatch):
    monkeypatch.setattr(ds, "_BV_NAV_DEADLINE_S", 60.0)
    class _Refusing:
        url = "https://app.bluevine.com/dashboard/home"
        def locator(self, *a, **k):
            raise RuntimeError("locator must not be touched")
        get_by_role = get_by_text = locator
    with pytest.raises(RuntimeError):
        ds._bv_goto_statements(_Refusing(), LOGIN)


def test_already_on_a_statements_url_is_a_no_op(ds):
    page = _Page({}, url="https://app.bluevine.com/dashboard/statements")
    assert ds._bv_goto_statements(page, LOGIN) == "statements"
    assert page.clicked == [] and page.gotos == []


def test_download_bluevine_captures_the_failed_hop(ds, monkeypatch):
    captured, pauses = [], []
    monkeypatch.setattr(ds, "_capture_failure", lambda page, label: captured.append(label) or [])
    monkeypatch.setattr(ds, "pause", lambda msg, prompt="": pauses.append(msg))
    monkeypatch.setattr(ds, "_record_download_attempt", lambda *a, **k: None)
    monkeypatch.setitem(ds.CONFIG["banks"]["bank_3"], "manual_steps", ["year"])
    page = _Page({'css:a[href="/dashboard/documents/"]': [_el("Documents")]})
    ds.download_bluevine(page, [], 9, 2026, dry_run=False, first_run=False)
    assert captured[0] == "bluevine-nav-statements"
    assert "Documents -> Banking Statements" in pauses[0]
    assert not re.search(r"Documents & Reports", pauses[0])


# ── year picker ──────────────────────────────────────────────────────────────

SLOT = 'css:div[role="button"][aria-haspopup="listbox"]'
MONTHS = 'css:[data-qa*="statement-download"]'


def _statements_page(shown_year=2026):
    page = _Page({
        SLOT: [_el("Account\nBluevine Checking (...8170)"), _el(str(shown_year))],
        MONTHS: [_el(f"{m} {shown_year}") for m in ("September", "August", "July")],
    }, url="https://app.bluevine.com/dashboard/statements")
    def _open_or_pick(pg, item):
        if item["text"] == str(shown_year):           # the slot was clicked → listbox opens
            for y in (2023, 2024, 2025, 2026):
                pg.elements[f"role:option:{y}"] = [_el(str(y))]
        elif item["text"] in ("2023", "2024", "2025", "2026") and f"role:option:{item['text']}" in pg.elements:
            y = item["text"]                          # an option was picked → table re-renders
            pg.elements[SLOT][1] = _el(y)
            pg.elements[MONTHS] = [_el(f"{m} {y}") for m in ("December", "November")]
    page.hooks.append(_open_or_pick)
    return page


def test_year_already_shown_is_not_touched(ds):
    page = _statements_page(2026)
    assert ds._bv_select_year(page, 2026) == "already"
    assert page.clicked == []


def test_year_is_picked_from_the_listbox_and_the_table_refresh_is_awaited(ds):
    page = _statements_page(2026)
    assert ds._bv_select_year(page, 2025) == "selected"
    assert page.clicked == ["2026", "2025"]
    assert page.elements[MONTHS][0]["text"] == "December 2025"


def test_year_slot_is_the_bare_year_not_the_account_slot(ds):
    page = _statements_page(2026)
    assert ds._bv_year_slot(page).first.inner_text() == "2026"


def test_missing_year_option_raises_so_the_caller_captures_and_pauses(ds):
    page = _statements_page(2026)
    with pytest.raises(Exception):
        ds._bv_select_year(page, 2019)


def test_year_step_captures_and_pauses_on_failure_instead_of_only_warning():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "modules" / "bank-downloader" / "scripts"
           / "download-statements.py").read_text(encoding="utf-8")
    assert "how = _bv_select_year(page, year)" in src
    assert 'get_by_role("button", name="Year")' not in src


# ── month link ───────────────────────────────────────────────────────────────

def test_month_link_is_the_full_month_year_text(ds):
    page = _statements_page(2026)
    assert ds._bv_month_link(page, "August", 2026).inner_text() == "August 2026"


def test_month_link_falls_back_to_bare_month_text_without_the_data_qa(ds):
    page = _Page({"text:August": [_el("August")]})
    assert ds._bv_month_link(page, "August", 2026).inner_text() == "August"
