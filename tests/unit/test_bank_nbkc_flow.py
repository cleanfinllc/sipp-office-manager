"""NBKC: the Q2 documents app (re-derived 2026-10-21 from an attended probe).

Statements & Docs → an IFRAME (extensions-prd.nbkc.com/view-documents) with
``div.year-group`` blocks: ``button.year-group-header`` + ``div.doc-list`` of
``q2-item.doc-row`` ("September — Statement", ``q2-btn.view-button``). View
opens the Q2 over-panel whose ``#overpanelIFrame`` src is the PDF; a context
request carrying the session returns ``%PDF`` (3/3 in the probe). The app
sometimes renders BLANK after the click until the page is reloaded.
The 2026-05 flow (Account dropdown → Period dropdown → "Download document")
no longer exists.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = (Path(__file__).resolve().parents[2] / "modules" / "bank-downloader" / "scripts"
       / "download-statements.py")


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    return download_statements_loader("_download_statements_nbkc_flow")


@pytest.fixture(autouse=True)
def _fast(ds, monkeypatch):
    monkeypatch.setattr(ds, "_NBKC_NAV_DEADLINE_S", 0.3)
    monkeypatch.setattr(ds, "_NBKC_ROWS_DEADLINE_S", 0.05)


# ── a very small DOM + locator model ─────────────────────────────────────────

class N:
    def __init__(self, tag, classes="", text="", visible=True, children=(), **attrs):
        self.tag, self.classes, self.text, self.visible = tag, set(classes.split()), text, visible
        self.attrs, self.children = attrs, list(children)
        self.clicks = 0

    def all_text(self):
        return " ".join([self.text] + [c.all_text() for c in self.children]).strip()

    def walk(self):
        for c in self.children:
            yield c
            yield from c.walk()


_SEL = re.compile(r'([a-z0-9-]+)?((?:[.#][\w-]+)*)((?:\[[^\]]+\])*)')


def _matches(node, sel):
    tag, cls_id, attrs = _SEL.fullmatch(sel.strip()).groups()
    if tag and node.tag != tag:
        return False
    for tok in re.findall(r'[.#][\w-]+', cls_id or ""):
        if tok[0] == "." and tok[1:] not in node.classes:
            return False
        if tok[0] == "#" and node.attrs.get("id") != tok[1:]:
            return False
    for a in re.findall(r'\[([^\]=]+)(?:="([^"]*)")?\]', attrs or ""):
        k, v = a
        if k not in node.attrs or (v and node.attrs[k] != v):
            return False
    return True


class Loc:
    def __init__(self, page, roots, sel=None, has_text=None, has=None, nodes=None):
        self.page, self.roots, self.sel, self.has_text, self.has, self._nodes = page, roots, sel, has_text, has, nodes

    def nodes(self):
        if self._nodes is not None:
            out = self._nodes
        else:
            out = [n for r in self.roots for n in r.walk() if _matches(n, self.sel)]
        if self.has_text is not None:
            ht = self.has_text
            out = [n for n in out if (ht.search(n.all_text()) if hasattr(ht, "search") else ht in n.all_text())]
        if self.has is not None:
            out = [n for n in out if Loc(self.page, [n], self.has.sel, self.has.has_text).nodes()]
        return out

    # Playwright surface used by the code under test
    @property
    def first(self):
        return Loc(self.page, self.roots, nodes=self.nodes()[:1])

    def count(self):
        return len(self.nodes())

    def is_visible(self):
        ns = self.nodes()
        return bool(ns) and ns[0].visible

    def filter(self, has=None, has_text=None):
        return Loc(self.page, self.roots, self.sel, has_text if has_text is not None else self.has_text, has, self._nodes)

    def locator(self, sel, has_text=None):
        return Loc(self.page, self.nodes(), sel, has_text)

    def get_attribute(self, name):
        ns = self.nodes()
        return ns[0].attrs.get(name) if ns else None

    def wait_for(self, state="visible", timeout=None):
        ok = self.is_visible() if state == "visible" else not self.is_visible()
        if not ok:
            raise TimeoutError(f"wait_for {state}: {self.sel}")

    def click(self, timeout=None):
        ns = self.nodes()
        if not ns:
            raise TimeoutError(f"click: nothing matched {self.sel}")
        ns[0].clicks += 1
        self.page.clicked.append(ns[0].all_text()[:40] or ns[0].tag)
        self.page.on_click(ns[0])


class Resp:
    def __init__(self, status, body, ctype):
        self.status, self._body, self.headers = status, body, {"content-type": ctype}

    def body(self):
        return self._body


class Frame:
    def __init__(self, page, url, root):
        self.page, self.url, self.root = page, url, root

    def locator(self, sel, has_text=None):
        return Loc(self.page, [self.root], sel, has_text)


class Page:
    def __init__(self, root, frames=(), url="https://secure.nbkc.com/nbkcbankonline/uux.aspx#/dashboard"):
        self.root, self.url = root, url
        self.frames = [Frame(self, url, root)] + [Frame(self, u, r) for u, r in frames]
        self.clicked, self.reloads, self.waits, self.gets = [], 0, 0, []
        self.hooks = []
        self.pdf = b"%PDF-1.4 fake"
        self.status = 200
        self.context = self

    class _Req:
        def __init__(self, page):
            self.page = page

        def get(self, url):
            self.page.gets.append(url)
            return Resp(self.page.status, self.page.pdf, "application/pdf" if self.page.pdf.startswith(b"%PDF") else "text/html")

    @property
    def request(self):
        return Page._Req(self)

    def locator(self, sel, has_text=None):
        return Loc(self, [self.root], sel, has_text)

    def get_by_role(self, role, name=None, exact=False):
        return Loc(self, [self.root], f'[role="{role}"][name="{name}"]')

    def wait_for_timeout(self, ms):
        self.waits += 1
        for h in list(self.hooks):
            h(self, "tick")

    def wait_for_load_state(self, *a, **k):
        pass

    def reload(self):
        self.reloads += 1
        for h in list(self.hooks):
            h(self, "reload")

    def on_click(self, node):
        for h in list(self.hooks):
            h(self, node)


def doc_root(years=((2026, ("September", "August"), True), (2025, ("December", "November"), False))):
    groups = []
    for year, months, expanded in years:
        header = N("button", "year-group-header", children=[N("span", "year-group-year", str(year)), N("span", "year-group-count", f"{len(months)} statements")])
        rows = [N("q2-item", "doc-row", children=[N("div", "", f"{m} — Statement"), N("q2-btn", "view-button", "View")], visible=expanded) for m in months]
        groups.append(N("div", "year-group", children=[header, N("div", "doc-list", children=rows)]))
    select = N("q2-select", "", children=[N("q2-option", "", "Business Account", value="5553229", **{"aria-selected": "true"})])
    return N("div", "app", children=[select, N("div", "doc-groups", children=groups)])


def statements_link(visible=True):
    return N("a", "menu-item", "Statements & Docs", visible=visible, role="link", name="Statements & Docs")


DOC_URL = "https://extensions-prd.nbkc.com/view-documents?tct-id=x"


def interactive(page):
    """Wire the model: header click expands its group; View opens the over-panel;
    btnClose removes it."""
    def hook(pg, ev):
        if ev == "tick" or ev == "reload":
            return
        node = ev
        if "year-group-header" in node.classes:
            grp = next(g for g in pg.frames[1].root.walk() if "year-group" in g.classes and node in g.walk())
            for r in grp.walk():
                if "doc-row" in r.classes:
                    r.visible = True
        elif "view-button" in node.classes:
            row_text = next(g.all_text() for g in pg.frames[1].root.walk() if "doc-row" in g.classes and node in g.walk())
            sess = re.sub(r"\W", "", row_text)
            pg.root.children.append(N("iframe", "", id="overpanelIFrame", src=f"https://extensions-prd.nbkc.com/q2/api/statements/view?session={sess}"))
            pg.root.children.append(N("q2-btn", "", "", **{"test-id": "btnClose"}))
        elif node.attrs.get("test-id") == "btnClose":
            pg.root.children = [c for c in pg.root.children if c.attrs.get("id") != "overpanelIFrame" and c.attrs.get("test-id") != "btnClose"]
    page.hooks.append(hook)
    return page


# ── navigation ───────────────────────────────────────────────────────────────

def test_statements_link_is_polled_then_rows_are_awaited_in_the_iframe(ds):
    page = interactive(Page(N("body", children=[statements_link(visible=False)]), frames=[(DOC_URL, doc_root())]))
    def _render(pg, ev):
        if ev == "tick" and pg.waits >= 2:
            pg.root.children[0].visible = True
    page.hooks.append(_render)
    fr = ds._nbkc_goto_statements(page)
    assert fr.url == DOC_URL
    assert page.clicked == ["Statements & Docs"]
    assert page.reloads == 0


def test_blank_documents_app_is_reloaded_once(ds):
    """Measured 2026-10-21: the Q2 extension rendered blank until a refresh."""
    blank = N("div", "app")
    page = interactive(Page(N("body", children=[statements_link()]), frames=[(DOC_URL, blank)]))
    def _after_reload(pg, ev):
        if ev == "reload":
            pg.frames[1].root = doc_root()
    page.hooks.append(_after_reload)
    fr = ds._nbkc_goto_statements(page)
    assert page.reloads == 1
    assert fr.locator("q2-item.doc-row").count() == 4


def test_rows_never_appearing_raises_after_the_reload(ds):
    page = Page(N("body", children=[statements_link()]), frames=[(DOC_URL, N("div", "app"))])
    with pytest.raises(RuntimeError, match="no statement rows"):
        ds._nbkc_goto_statements(page)
    assert page.reloads == 1


def test_missing_link_names_itself(ds):
    page = Page(N("body"))
    with pytest.raises(RuntimeError, match="Statements & Docs"):
        ds._nbkc_goto_statements(page)


# ── fetching a statement ─────────────────────────────────────────────────────

def test_view_then_fetch_the_panel_iframe_pdf_then_close(ds, tmp_path):
    page = interactive(Page(N("body"), frames=[(DOC_URL, doc_root())]))
    fr = page.frames[1]
    dest = ds._nbkc_fetch_statement(page, fr, "September", 2026, tmp_path / "NBKC_5553229_09_2026.pdf")
    assert dest.read_bytes().startswith(b"%PDF")
    assert page.gets and "statements/view?session=" in page.gets[0]
    assert page.clicked[0] == "View"
    assert page.locator("#overpanelIFrame").count() == 0, "panel must be closed for the next row"


def test_collapsed_year_group_is_expanded_first(ds, tmp_path):
    page = interactive(Page(N("body"), frames=[(DOC_URL, doc_root())]))
    fr = page.frames[1]
    dest = ds._nbkc_fetch_statement(page, fr, "December", 2025, tmp_path / "x.pdf")
    assert dest.exists()
    assert page.clicked[0].startswith("2025"), page.clicked     # the header, before View
    assert "DecemberStatement" in page.gets[0]


def test_month_row_is_scoped_to_its_year(ds, tmp_path):
    """'December — Statement' exists under 2025 AND 2024; only the asked year's row is used."""
    root = doc_root(years=((2025, ("December",), False), (2024, ("December",), False)))
    page = interactive(Page(N("body"), frames=[(DOC_URL, root)]))
    ds._nbkc_fetch_statement(page, page.frames[1], "December", 2024, tmp_path / "x.pdf")
    assert page.clicked[0].startswith("2024")


def test_non_pdf_answer_raises_and_still_closes_the_panel(ds, tmp_path):
    page = interactive(Page(N("body"), frames=[(DOC_URL, doc_root())]))
    page.pdf = b"<html>session expired</html>"
    with pytest.raises(RuntimeError, match="viewer URL answered"):
        ds._nbkc_fetch_statement(page, page.frames[1], "August", 2026, tmp_path / "x.pdf")
    assert page.locator("#overpanelIFrame").count() == 0
    assert not (tmp_path / "x.pdf").exists()


def test_missing_month_row_raises(ds, tmp_path):
    page = interactive(Page(N("body"), frames=[(DOC_URL, doc_root())]))
    with pytest.raises(RuntimeError, match="no 'March — Statement' row under 2026"):
        ds._nbkc_fetch_statement(page, page.frames[1], "March", 2026, tmp_path / "x.pdf")


# ── account picker ───────────────────────────────────────────────────────────

def test_account_already_selected_is_left_alone(ds):
    page = Page(N("body"), frames=[(DOC_URL, doc_root())])
    assert ds._nbkc_select_account(page.frames[1], "5553229") == "already"
    assert page.clicked == []


def test_unknown_account_is_reported_not_guessed(ds):
    page = Page(N("body"), frames=[(DOC_URL, doc_root())])
    assert ds._nbkc_select_account(page.frames[1], "9999999") == "absent"


# ── the 2026-05 flow is gone ─────────────────────────────────────────────────

def test_old_dropdown_flow_is_not_referenced():
    src = SRC.read_text(encoding="utf-8")
    assert 'name="Download document"' not in src
    assert "q2-select:nth-child(2)" not in src
    assert "_nbkc_fetch_statement(page, frame, month_word, year," in src
    assert "#user_id" in src and "#password" in src
