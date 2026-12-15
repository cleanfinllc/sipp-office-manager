"""The AP Tools → Filing Audit tab, in a REAL browser.

Loads the real `dashboard.html` into headless Chromium, serves synthetic
findings from a route handler, and records every decide request. Asserts:

  * the tab lists the open findings and the vendor folder registry;
  * Approve sends the folder as the operator EDITED it, not as proposed;
  * Reject sends a reject and the row leaves the open list;
  * a refused approval is shown, and the finding stays.

No server, no database, no network.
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
    return tpl.render(csrf_token=lambda: "x", current_user_json=json.dumps(_USER), splash_ms=0)


def _findings():
    return [
        {"id": 11, "kind": "vendor_split", "status": "open", "invoice_ids": [1, 2],
         "summary": "Carrow Risk: 3 filed bill(s) in 2 folders.",
         "proposal": {"action": "refile", "vendor_name": "Carrow Risk",
                      "folder": "Insurance - Carrow Risk",
                      "moves": [{"id": 1, "from": "Fairhaven Solar LLC"}, {"id": 2, "from": "Brokers"}]},
         "evidence": {"reason": "model: insurer"}},
        {"id": 12, "kind": "dismissed_bill", "status": "open", "invoice_ids": [9],
         "summary": "Dismissed #9 looks like a bill: Northwind Legal #2153 $521.00.",
         "proposal": {"action": "restore", "to_status": "fetched"},
         "evidence": {"reason": "legal fees owed", "file": "invoice_2153.pdf"}},
    ]


class _Server:
    def __init__(self, page, refuse=frozenset()):
        self.findings = _findings()
        self.decisions: list[tuple[int, dict]] = []
        self.refuse = set(refuse)
        html = _render()

        def handler(route):
            url = route.request.url
            if url.rstrip("/") == BASE:
                return route.fulfill(status=200, content_type="text/html", body=html)
            path = url[len(BASE):].split("?")[0] if url.startswith(BASE) else ""
            if path == "/api/ap/filing-audit":
                body = {"findings": [f for f in self.findings if f["status"] == "open"],
                        "counts": {"open": sum(f["status"] == "open" for f in self.findings)},
                        "registry": [{"vendor_name": "Northwind Legal", "folder": "Legal - Northwind Legal",
                                      "status": "proposed", "source": "history", "decided_by": None}]}
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
            if path.startswith("/api/ap/filing-audit/") and path.endswith("/decide"):
                fid = int(path.split("/")[4])
                body = json.loads(route.request.post_data or "{}")
                self.decisions.append((fid, body))
                if fid in self.refuse:
                    return route.fulfill(status=409, content_type="application/json",
                                         body=json.dumps({"ok": False, "error": "finding is rejected, not open"}))
                for f in self.findings:
                    if f["id"] == fid:
                        f["status"] = "approved" if body["decision"] == "approve" else "rejected"
                out = {"ok": True, "id": fid, "status": "approved" if body["decision"] == "approve" else "rejected"}
                if fid == 11 and body["decision"] == "approve":
                    out["closeout"] = {"started": True}
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(out))
            if url.startswith(BASE):
                return route.fulfill(status=200, content_type="application/json", body="{}")
            return route.fulfill(status=200, content_type="application/javascript", body="")

        page.route("**/*", handler)
        page.on("dialog", lambda d: d.accept())
        page.goto(BASE + "/")
        page.wait_for_function("typeof switchApSubTab === 'function'")
        page.evaluate("switchTab('ap-tools')")
        page.evaluate("switchApSubTab('filing-audit')")
        page.wait_for_function("document.querySelectorAll('#ap-audit-table tr[data-audit-id]').length > 0")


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


def _rows(page):
    return page.evaluate("[...document.querySelectorAll('#ap-audit-table tr[data-audit-id]')]"
                         ".map(r => +r.dataset.auditId)")


def test_the_tab_lists_findings_and_the_registry(page):
    _Server(page)
    assert _rows(page) == [11, 12]
    assert page.evaluate("document.getElementById('ap-audit-badge').textContent") == "(2)"
    assert "Legal - Northwind Legal" in page.evaluate("document.getElementById('ap-registry-table').textContent")
    assert page.evaluate("document.getElementById('ap-sub-filing-audit').style.display") == ""


def test_approve_sends_the_edited_folder_and_starts_filing(page):
    s = _Server(page)
    page.fill("#ap-audit-folder-11", "Insurance - Carrow Risk Brokers")
    page.evaluate("document.querySelector('tr[data-audit-id=\"11\"] .approve-btn').click()")
    page.wait_for_function("document.getElementById('ap-audit-msg').textContent.includes('approved')")
    assert s.decisions == [(11, {"decision": "approve", "folder": "Insurance - Carrow Risk Brokers"})]
    assert "Filing started" in page.evaluate("document.getElementById('ap-audit-msg').textContent")
    page.wait_for_function("document.querySelectorAll('#ap-audit-table tr[data-audit-id]').length === 1")
    assert _rows(page) == [12]


def test_reject_removes_the_row(page):
    s = _Server(page)
    page.evaluate("document.querySelector('tr[data-audit-id=\"12\"] .dismiss-btn').click()")
    page.wait_for_function("document.querySelectorAll('#ap-audit-table tr[data-audit-id]').length === 1")
    assert s.decisions == [(12, {"decision": "reject", "folder": None})]


def test_a_refused_approval_is_shown_and_the_finding_stays(page):
    _Server(page, refuse={12})
    page.evaluate("document.querySelector('tr[data-audit-id=\"12\"] .approve-btn').click()")
    page.wait_for_function("document.getElementById('ap-audit-msg').textContent.includes('Not saved')")
    assert "not open" in page.evaluate("document.getElementById('ap-audit-msg').textContent")
    assert _rows(page) == [11, 12]
