"""The vendor folder registry and the weekly filing audit (2026-12-13).

Step 4 chose a folder per invoice and nothing compared the answers: one
insurer's seven per-LLC bills landed in five folders, two named after our own
LLCs. Real bills dismissed as "payment notices" were never looked at again.
What this pins:

* step 4 files a registered vendor to its folder with no model call, below a
  row's own explicit folder and above VENDOR_MAP and Gemini;
* per-site O&M folders ("OM - <site> - <vendor>") never enter the registry —
  the O&M cost scan takes the project from that folder name;
* the audit's checks: unrouted, split vendor, entity-named folder, an O&M
  vendor with bills outside its site folders (manual), history seeding;
* a set-aside document becomes a restore proposal only when the model says it
  is a bill we owe and no accepted copy exists; an unavailable model is not a
  verdict;
* proposals are applied only through apply_finding, by a person, and only by
  the admin/finance route.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[2]
AP = ROOT / "modules" / "ap-checker" / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(AP))

import folder_registry as reg  # noqa: E402
import step5_audit as audit  # noqa: E402

PARENT = "Heliodyne Holdings LLC"
LLCS = ["Fairhaven Solar LLC", "Pine Hollow Solar LLC"]
ROOT_DIR = "Invoices"


class _Cur:
    def __init__(self, rows=(), rowcount=1):
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Conn:
    """Records every statement; answers the few SELECTs the code under test issues."""

    def __init__(self, answers=None):
        self.sql: list[tuple[str, tuple]] = []
        self.answers = answers or {}

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        self.sql.append((flat, params))
        for needle, rows in self.answers.items():
            if needle in flat:
                return _Cur(rows(params) if callable(rows) else rows)
        return _Cur()

    def inserts(self, table):
        return [p for s, p in self.sql if s.startswith(f"INSERT INTO {table}")]


# ── Registry ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name, site", [
    ("OM - Pine Hollow - Acme Pest", True),
    ("OM - Fairhaven -DG Bright Line Electric", True),   # the scan's dash variant
    ("OM - Renewable Shield", False),                     # vendor-only O&M folder
    ("Legal - Northwind Legal", False),
    ("Insurance - Carrow Risk", False),
])
def test_site_folders_are_recognised_like_the_om_scan_does(name, site):
    assert reg.is_site_folder(name) is site


def test_site_and_control_folders_are_never_registered():
    assert not reg.registrable("Acme Pest", "OM - Pine Hollow - Acme Pest")
    assert not reg.registrable("Acme Pest", "_Unrouted")
    assert not reg.registrable("Acme Pest", "_Review")
    assert reg.registrable("Acme Pest", "Acme Pest")
    assert not reg.registrable("", "Acme Pest")


def test_lookup_ignores_a_site_folder_entry_and_matches_on_the_normalised_key():
    registry = {"acme pest": {"folder": "Acme Pest", "status": "proposed"},
                "bright line electric": {"folder": "OM - Fairhaven - Bright Line Electric",
                                         "status": "confirmed"}}
    assert reg.lookup(registry, "Acme Pest, Inc.")["folder"] == "Acme Pest"
    assert reg.lookup(registry, "Bright Line Electric LLC") is None


def test_proposed_never_overwrites_confirmed_does():
    conn = _Conn()
    reg.record(conn, "Acme Pest", "Acme Pest")
    reg.record(conn, "Acme Pest", "Pest - Acme", status="confirmed", source="audit",
               decided_by="ops@example.com")
    proposed, confirmed = conn.sql[0][0], conn.sql[1][0]
    assert "ON CONFLICT (vendor_key) DO NOTHING" in proposed
    assert "ON CONFLICT (vendor_key) DO UPDATE" in confirmed and "'confirmed'" in confirmed
    with pytest.raises(ValueError):
        reg.record(conn, "Acme Pest", "Acme Pest", status="maybe")


# ── Step 4 routing ────────────────────────────────────────────────────────────

@pytest.fixture()
def step4(monkeypatch):
    import step4_file
    gemini = mock.MagicMock(return_value=("Somewhere Else", 0.99, "model"))
    monkeypatch.setattr(step4_file, "resolve_folder_with_llm", gemini)
    monkeypatch.setattr(step4_file, "list_invoices_folders", lambda *a, **k: ["Somewhere Else"])
    step4_file._gemini = gemini
    return step4_file


def _row(vendor, folder=None, score=0):
    return {"vendor_name": vendor, "vendor_folder": folder, "vendor_match_score": score}


def test_a_registered_vendor_is_filed_to_its_folder_without_the_model(step4):
    registry = {"carrow risk": {"folder": "Insurance - Carrow Risk", "status": "proposed"}}
    folder, method = step4.resolve_destination_folder(
        _row("Carrow Risk LLC"), {"carrow risk llc": "Mapped"}, ROOT_DIR, {}, registry=registry)
    assert folder == "Insurance - Carrow Risk" and method.startswith("registry")
    step4._gemini.assert_not_called()


def test_a_rows_own_folder_still_beats_the_registry(step4):
    registry = {"carrow risk": {"folder": "Insurance - Carrow Risk", "status": "confirmed"}}
    folder, _ = step4.resolve_destination_folder(
        _row("Carrow Risk", "Hand Picked", 1.0), {}, ROOT_DIR, {}, registry=registry)
    assert folder == "Hand Picked"


def test_without_an_entry_routing_is_unchanged(step4):
    folder, method = step4.resolve_destination_folder(_row("Carrow Risk"), {}, ROOT_DIR, {},
                                                      registry={})
    assert folder == "Somewhere Else" and method.startswith("Gemini")


def test_step4_records_a_first_filing_and_tolerates_a_missing_table():
    src = (AP / "step4_file.py").read_text()
    body = src.split("def check_closeout")[1]
    assert "_load_registry(conn)" in body
    assert 'record(conn, row["vendor_name"], folder_name, source="filing")' in body
    loader = src.split("def _load_registry")[1].split("\ndef ")[0]
    assert "SAVEPOINT step4_registry" in loader and "ROLLBACK TO SAVEPOINT" in loader


# ── Structural checks ────────────────────────────────────────────────────────

def _filed(i, vendor, folder, status="filed", llc=None):
    return {"id": i, "vendor_name": vendor, "status": status,
            "filed_path": f"{ROOT_DIR}/{folder}/{i}.pdf", "billed_to_llc": llc,
            "description": "premium", "attachment_filename": f"{i}.pdf"}


def _structural(rows, registry=None, existing=None, model=None, monkeypatch=None):
    conn = _Conn()
    if model is not None:
        monkeypatch.setattr(audit, "propose_folder", model)
    findings, notes = audit.structural_findings(
        conn, rows, registry if registry is not None else {}, ["Acme Pest", "Legal - Northwind Legal"],
        ROOT_DIR, PARENT, LLCS, existing or {}, dry_run=False, ask_model=model is not None)
    return conn, findings, notes


def test_a_vendor_split_across_folders_is_one_refile_proposal(monkeypatch):
    rows = [_filed(1, "Carrow Risk LLC", "Fairhaven Solar LLC", llc="Fairhaven Solar LLC"),
            _filed(2, "Carrow Risk", "Brokerage One"),
            _filed(3, "Carrow Risk", "Brokerage One", status="paid")]
    model = mock.MagicMock(return_value=("Insurance - Carrow Risk", "insurer"))
    _c, findings, _n = _structural(rows, model=model, monkeypatch=monkeypatch)
    (f,) = findings
    assert f.kind == "vendor_split" and f.proposal["action"] == "refile"
    assert f.proposal["folder"] == "Insurance - Carrow Risk"
    assert sorted(m["id"] for m in f.proposal["moves"]) == [1, 2, 3]
    assert f.fingerprint == "vendor_split:carrow risk:Brokerage One|Fairhaven Solar LLC"
    assert f.evidence["entity_folders"] == ["Fairhaven Solar LLC"]


def test_the_registry_folder_is_the_target_and_the_model_is_not_asked(monkeypatch):
    rows = [_filed(1, "Carrow Risk", "A"), _filed(2, "Carrow Risk", "Insurance - Carrow Risk")]
    model = mock.MagicMock()
    registry = {"carrow risk": {"folder": "Insurance - Carrow Risk", "status": "confirmed"}}
    _c, (f,), _n = _structural(rows, registry=registry, model=model, monkeypatch=monkeypatch)
    model.assert_not_called()
    assert [m["id"] for m in f.proposal["moves"]] == [1]


def test_a_previous_findings_target_is_reused_so_the_name_does_not_drift(monkeypatch):
    rows = [_filed(1, "Carrow Risk", "A"), _filed(2, "Carrow Risk", "B")]
    existing = {"vendor_split:carrow risk:A|B": {"status": "open",
                                                  "proposal": {"folder": "Insurance - Carrow Risk"}}}
    model = mock.MagicMock()
    _c, (f,), _n = _structural(rows, existing=existing, model=model, monkeypatch=monkeypatch)
    model.assert_not_called()
    assert f.proposal["folder"] == "Insurance - Carrow Risk"


def test_one_folder_named_after_our_entity_is_flagged(monkeypatch):
    rows = [_filed(1, "Carrow Risk", "Pine Hollow Solar LLC")]
    model = mock.MagicMock(return_value=("Insurance - Carrow Risk", "insurer"))
    _c, (f,), _n = _structural(rows, model=model, monkeypatch=monkeypatch)
    assert f.kind == "entity_folder" and f.proposal["folder"] == "Insurance - Carrow Risk"


def test_an_om_vendor_filed_per_site_is_correct_and_seeds_nothing(monkeypatch):
    rows = [_filed(1, "Acme Pest", "OM - Pine Hollow - Acme Pest"),
            _filed(2, "Acme Pest", "OM - Fairhaven - Acme Pest")]
    conn, findings, notes = _structural(rows, model=mock.MagicMock(), monkeypatch=monkeypatch)
    assert findings == [] and not conn.inserts("vendor_folder_registry")


def test_an_om_vendor_with_bills_outside_its_site_folders_needs_a_person(monkeypatch):
    rows = [_filed(1, "Acme Pest", "OM - Pine Hollow - Acme Pest"),
            _filed(2, "Acme Pest Inc.", "Acme Pest")]
    model = mock.MagicMock()
    _c, (f,), _n = _structural(rows, model=model, monkeypatch=monkeypatch)
    model.assert_not_called()
    assert f.kind == "vendor_split" and f.proposal["action"] == "manual"
    assert f.invoice_ids == [2] and "per site" in f.summary


def test_a_vendor_whose_history_agrees_is_seeded_without_a_finding():
    conn, findings, notes = _structural([_filed(1, "Northwind Legal LLP", "Legal - Northwind Legal"),
                                         _filed(2, "Northwind Legal", "Legal - Northwind Legal")])
    assert findings == [] and notes["registry_seeded"] == 1
    (params,) = conn.inserts("vendor_folder_registry")
    assert params[:3] == ("northwind legal", "Northwind Legal LLP", "Legal - Northwind Legal")
    assert params[3] == "history"


def test_unrouted_bills_get_a_folder_proposal(monkeypatch):
    rows = [{"id": 7, "vendor_name": "Registered Agents Co", "status": "unrouted",
             "filed_path": f"{ROOT_DIR}/Inbox/_Unrouted/7.pdf", "billed_to_llc": None,
             "description": "annual fee", "attachment_filename": "7.pdf"}]
    model = mock.MagicMock(return_value=("Corporate - Registered Agents Co", "agent"))
    _c, (f,), _n = _structural(rows, model=model, monkeypatch=monkeypatch)
    assert f.kind == "unrouted" and f.invoice_ids == [7]
    assert f.proposal == {"action": "refile", "vendor_name": "Registered Agents Co",
                          "folder": "Corporate - Registered Agents Co",
                          "moves": [{"id": 7, "from": "_Unrouted"}]}


def test_a_vendor_that_is_our_own_entity_is_not_audited(monkeypatch):
    rows = [_filed(1, "Fairhaven Solar LLC", "A"), _filed(2, "Fairhaven Solar", "B")]
    _c, findings, _n = _structural(rows, model=mock.MagicMock(), monkeypatch=monkeypatch)
    assert findings == []


@pytest.mark.parametrize("name, ok", [
    ("Insurance - Carrow Risk", "Insurance - Carrow Risk"),
    ("acme pest", "Acme Pest"),                       # reuses the existing folder
    ("Fairhaven Solar LLC", None),                    # our entity
    ("_Unrouted", None),
    ("OM - Pine Hollow - Carrow Risk", None),         # a site folder is not a vendor folder
    ("Bad/Name", None),
    ("", None),
])
def test_folder_names_from_the_model_are_validated(name, ok):
    got, _why = audit.validate_folder_name(name, ["Acme Pest"], PARENT, LLCS)
    assert got == ok


# ── Set-aside documents ──────────────────────────────────────────────────────

class _Store:
    def read_bytes(self, path):
        return b"%PDF"


def _doc(i, path="Invoices/Inbox/_Review/invoice_2153.pdf", status="dismissed", cls="payment_notice"):
    return {"id": i, "status": status, "classification": cls, "vendor_name": None,
            "invoice_number": None, "amount_due": None, "attachment_filename": path.split("/")[-1],
            "email_subject": "Invoice 2153", "email_sender": "billing@northwind.example",
            "inbox_path": path, "filed_path": None,
            "error_message": "payment notice signal matched: 'remittance\\s+advice'"}


def _screen(monkeypatch, docs, verdict, twin=None, text="Invoice 2153 balance due"):
    monkeypatch.setattr(audit, "_document_text", lambda store, row: text)
    monkeypatch.setattr(audit, "screen_document", mock.MagicMock(return_value=verdict))
    monkeypatch.setattr(audit, "find_duplicate", lambda *a, **k: twin)
    conn = _Conn()
    return audit.bill_findings(conn, _Store(), docs, dict(audit.DEFAULTS), PARENT, LLCS)


BILL = {"is_bill": True, "vendor": "Northwind Legal LLP", "invoice_number": "2153",
        "amount": 521.0, "confidence": 0.95, "reason": "legal fees owed"}


def test_a_dismissed_bill_becomes_a_restore_proposal(monkeypatch):
    (f,), notes = _screen(monkeypatch, [_doc(1)], BILL)
    assert f.kind == "dismissed_bill" and f.status == "open"
    assert f.proposal == {"action": "restore", "to_status": "fetched"}
    assert f.fingerprint == "bill:1" and "$521.00" in f.summary
    assert notes["screened"] == 1


def test_a_word_bill_goes_back_to_review_not_to_parse(monkeypatch):
    doc = _doc(2, path="Invoices/Inbox/_Review/INV#88 Pine Hollow.docx", cls="non_pdf_invoice")
    (f,), _ = _screen(monkeypatch, [doc], BILL)
    assert f.proposal["to_status"] == "review"


def test_not_a_bill_or_unsure_is_cleared_so_it_is_asked_once(monkeypatch):
    (f,), _ = _screen(monkeypatch, [_doc(3)], {**BILL, "is_bill": False})
    assert f.status == "cleared"
    (g,), _ = _screen(monkeypatch, [_doc(4)], {**BILL, "confidence": 0.5})
    assert g.status == "cleared"


def test_an_accepted_copy_clears_the_finding(monkeypatch):
    (f,), _ = _screen(monkeypatch, [_doc(5)], BILL, twin={"id": 99, "status": "filed"})
    assert f.status == "cleared" and "#99" in f.evidence["reason"]


def test_an_unavailable_model_stores_nothing(monkeypatch):
    findings, notes = _screen(monkeypatch, [_doc(6)], None)
    assert findings == [] and notes["model_unavailable"] == 1


def test_candidates_skip_ar_screened_and_noise():
    rows = [
        {**_doc(1)},                                                           # payment notice
        {**_doc(2, cls="ar_remittance")},                                      # AR: never
        {**_doc(3, cls="other"), "attachment_filename": "site-photo.jpg", "email_subject": "Visit"},
        {**_doc(4, cls="other"), "attachment_filename": "PaymentInvoice_085.pdf"},  # invoice word
        {**_doc(5)},                                                           # already screened
    ]
    conn = _Conn({"FROM invoices WHERE status IN ('dismissed', 'review')": rows})
    got = audit.bill_candidates(conn, dict(audit.DEFAULTS), {"bill:5": {}}, audit.datetime.now(audit.timezone.utc))
    assert [r["id"] for r in got] == [1, 4]


# ── Applying, and only by a person ───────────────────────────────────────────

def test_apply_finding_is_the_only_writer_and_no_agent_calls_it():
    for path in (AP / "run-ap-checker.py", AP / "step4_file.py", AP / "step1_fetch.py",
                 AP / "step2_parse.py"):
        assert "apply_finding" not in path.read_text(), path.name
    ap_py = (ROOT / "dashboard" / "blueprints" / "ap.py").read_text()
    route = ap_py.split("def api_ap_filing_audit_decide")[0].rsplit("@ap_bp.route", 1)[1]
    assert '@require_role("admin", "finance")' in route


def test_run_audit_writes_findings_only():
    """The audit stores proposals and seeds proposed registry entries. It never
    changes an invoice row."""
    src = (AP / "step5_audit.py").read_text()
    run = src.split("def run_audit")[1].split("\nclass AuditActionError")[0]
    checks = src.split("def structural_findings")[1].split("\ndef save_findings")[0]
    for body in (run, checks):
        assert not re.search(r"UPDATE\s+invoices", body)


def test_the_weekly_run_audits_and_an_on_demand_pull_does_not():
    src = (AP / "run-ap-checker.py").read_text()
    assert '(run_all and not args.no_summary) or args.audit_only' in src
    assert "args.audit_only" in src.split("only_flags = [")[1].split("]")[0]


# ── The route ─────────────────────────────────────────────────────────────────

def _user():
    u = mock.Mock()
    u.is_authenticated = True
    u.is_platform_admin = True
    u.roles = frozenset({"admin"})
    u.email = "someone@example.com"
    u.has_role.side_effect = lambda *r, portfolio=None: True
    u.entitled_portfolios.return_value = None
    return u


@pytest.fixture()
def client(monkeypatch):
    from dashboard.blueprints import ap
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.secret_key = "filing-audit-test"
    app.register_blueprint(ap.ap_bp)
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")
    monkeypatch.setattr("core.auth.current_user", _user())
    conn = mock.MagicMock()
    monkeypatch.setattr(ap, "get_connection", lambda _m: conn)
    monkeypatch.setattr(ap, "_invalidate_triage_cache", mock.MagicMock())
    monkeypatch.setattr(ap, "write_audit_event", mock.MagicMock())
    closeout = mock.MagicMock(return_value={"started": True, "execution_name": "x"})
    monkeypatch.setattr(ap, "_start_ap_closeout", closeout)
    return app.test_client(), conn, closeout


def test_an_approved_refile_starts_filing(client, monkeypatch):
    c, conn, closeout = client
    monkeypatch.setattr(audit, "apply_finding", mock.MagicMock(
        return_value={"id": 4, "kind": "vendor_split", "status": "approved",
                      "folder": "Insurance - Carrow Risk", "needs_closeout": True}))
    r = c.post("/api/ap/filing-audit/4/decide", json={"decision": "approve"})
    assert r.status_code == 200 and r.get_json()["closeout"]["started"]
    conn.commit.assert_called_once()
    closeout.assert_called_once()


def test_a_stale_finding_is_refused_and_rolled_back(client, monkeypatch):
    c, conn, closeout = client
    monkeypatch.setattr(audit, "apply_finding",
                        mock.MagicMock(side_effect=audit.AuditActionError("finding is rejected, not open")))
    r = c.post("/api/ap/filing-audit/4/decide", json={"decision": "approve"})
    assert r.status_code == 409 and "not open" in r.get_json()["error"]
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    closeout.assert_not_called()


def test_a_bad_decision_is_a_400(client):
    c, _conn, _ = client
    assert c.post("/api/ap/filing-audit/4/decide", json={"decision": "maybe"}).status_code == 400


# ── The page ──────────────────────────────────────────────────────────────────

def test_the_page_has_the_tab_and_every_handler_it_names():
    html = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    assert "switchApSubTab('filing-audit')" in html and "id=\"ap-sub-filing-audit\"" in html
    for fn in ("loadFilingAudit", "setFilingAuditStatus", "decideFilingAudit",
               "renderFilingAudit", "renderFolderRegistry"):
        assert f"function {fn}(" in html, fn
    assert "/api/ap/filing-audit/${id}/decide" in html
