"""The filing audit and vendor folder registry against a REAL Postgres.

What the unit fakes cannot show: the integer-array and JSONB parameters through
CompatibleConnection, `RETURNING (xmax = 0)` on the upsert, `FOR UPDATE`, the
CHECK constraints, and that an approval changes exactly the rows it names.
Every row carries a unique marker and is deleted afterwards. Needs ap_db at
migration 0006 (local test stack).
"""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AP = ROOT / "modules" / "ap-checker" / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(AP))


def _db_reason() -> str:
    try:
        from db.connection import get_connection
        with get_connection("ap") as c:
            c.execute("SELECT 1 FROM filing_audit_findings LIMIT 1")
            c.execute("SELECT 1 FROM vendor_folder_registry LIMIT 1")
        return ""
    except Exception as exc:  # pragma: no cover - environment gate
        return f"ap_db with migration 0006 unreachable: {exc}"


pytestmark = pytest.mark.skipif(bool(_db_reason()), reason=_db_reason() or "n/a")


@pytest.fixture()
def marker():
    return f"audtest{uuid.uuid4().hex[:10]}"


@pytest.fixture()
def conn(marker):
    from db.connection import get_connection
    c = get_connection("ap")
    yield c
    c.rollback()
    c.execute("DELETE FROM filing_audit_findings WHERE fingerprint LIKE ?", (f"%{marker}%",))
    c.execute("DELETE FROM vendor_folder_registry WHERE vendor_key LIKE ?", (f"%{marker}%",))
    c.execute("DELETE FROM invoices WHERE gmail_message_id LIKE ?", (f"{marker}%",))
    c.commit()
    c.close()


def _invoice(conn, marker, name, status, filed_path=None, inbox_path=None, cls=None):
    return conn.execute(
        "INSERT INTO invoices (gmail_message_id, attachment_filename, status, filed_path, "
        "inbox_path, vendor_name, classification) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (f"{marker}-{name}", f"{name}.pdf", status, filed_path, inbox_path,
         f"Carrow Risk {marker}", cls)).fetchone()["id"]


def _get(conn, rid):
    return dict(conn.execute("SELECT * FROM invoices WHERE id = ?", (rid,)).fetchone())


def test_registry_proposed_then_confirmed(conn, marker):
    import folder_registry as reg
    vendor = f"Carrow Risk {marker} LLC"
    assert reg.record(conn, vendor, "Brokerage One")
    assert not reg.record(conn, vendor, "Somewhere Else")          # proposed never overwrites
    assert reg.lookup(reg.load_registry(conn), vendor)["folder"] == "Brokerage One"
    assert reg.record(conn, vendor, "Insurance - Carrow Risk", status="confirmed",
                      source="audit", decided_by="ops@example.com")
    entry = reg.lookup(reg.load_registry(conn), vendor)
    assert entry == {**entry, "folder": "Insurance - Carrow Risk", "status": "confirmed"}
    conn.commit()


def test_findings_upsert_reject_and_resolve(conn, marker):
    import step5_audit as audit
    a, b = _invoice(conn, marker, "a", "filed"), _invoice(conn, marker, "b", "filed")
    fp = f"vendor_split:{marker}:A|B"
    f = audit.Finding(kind="vendor_split", fingerprint=fp, summary="split", vendor_key=marker,
                      invoice_ids=[a, b], proposal={"action": "refile", "folder": "X",
                                                     "moves": [{"id": a, "from": "A"}]})
    counts = audit.save_findings(conn, [f], {fp})
    assert counts.get("new_open") == 1
    assert audit.save_findings(conn, [f], {fp}).get("new_open") is None    # an update, not new
    row = conn.execute("SELECT invoice_ids, proposal, status FROM filing_audit_findings "
                       "WHERE fingerprint = ?", (fp,)).fetchone()
    assert list(row["invoice_ids"]) == [a, b]
    proposal = row["proposal"] if isinstance(row["proposal"], dict) else json.loads(row["proposal"])
    assert proposal["folder"] == "X" and row["status"] == "open"
    # not seen this run -> resolved; seen again -> reopened
    assert audit.save_findings(conn, [], set()).get("resolved", 0) >= 1
    audit.save_findings(conn, [f], {fp})
    st = conn.execute("SELECT status FROM filing_audit_findings WHERE fingerprint = ?", (fp,)).fetchone()
    assert st["status"] == "open"
    conn.commit()


def test_approving_a_refile_points_only_the_moved_rows_at_the_folder(conn, marker):
    import step5_audit as audit
    filed = _invoice(conn, marker, "filed", "filed", filed_path=f"Invoices/A/{marker}-1.pdf")
    paid = _invoice(conn, marker, "paid", "paid", filed_path=f"Invoices/B/{marker}-2.pdf")
    other = _invoice(conn, marker, "other", "filed", filed_path=f"Invoices/C/{marker}-3.pdf")
    fid = conn.execute(
        "INSERT INTO filing_audit_findings (fingerprint, kind, vendor_key, invoice_ids, summary, proposal) "
        "VALUES (?, 'vendor_split', ?, ?, 's', ?::jsonb) RETURNING id",
        (f"vendor_split:{marker}", marker, [filed, paid],
         json.dumps({"action": "refile", "vendor_name": f"Carrow Risk {marker}",
                     "folder": "Insurance - Carrow Risk",
                     "moves": [{"id": filed, "from": "A"}, {"id": paid, "from": "B"}]}))).fetchone()["id"]

    result = audit.apply_finding(conn, fid, "approve", "ops@example.com")
    assert result["needs_closeout"] and result["folder"] == "Insurance - Carrow Risk"

    f1, f2, f3 = _get(conn, filed), _get(conn, paid), _get(conn, other)
    assert (f1["status"], f1["filed_path"], f1["inbox_path"]) == ("approved", None, f"Invoices/A/{marker}-1.pdf")
    assert (f2["status"], f2["filed_path"], f2["inbox_path"]) == ("paid", None, f"Invoices/B/{marker}-2.pdf")
    assert f1["vendor_folder"] == f2["vendor_folder"] == "Insurance - Carrow Risk"
    assert f3["status"] == "filed" and f3["filed_path"] == f"Invoices/C/{marker}-3.pdf"
    reg = conn.execute("SELECT folder, status FROM vendor_folder_registry WHERE vendor_key = ?",
                       (f"carrow risk {marker}",)).fetchone()
    assert dict(reg) == {"folder": "Insurance - Carrow Risk", "status": "confirmed"}

    with pytest.raises(audit.AuditActionError, match="not open"):
        audit.apply_finding(conn, fid, "approve", "ops@example.com")
    conn.commit()


def test_approving_a_restore_sends_the_row_back_once(conn, marker):
    import step5_audit as audit
    rid = _invoice(conn, marker, "notice", "dismissed",
                   inbox_path=f"Invoices/Inbox/_Review/{marker}.pdf", cls="payment_notice")
    fid = conn.execute(
        "INSERT INTO filing_audit_findings (fingerprint, kind, invoice_ids, summary, proposal) "
        "VALUES (?, 'dismissed_bill', ?, 's', ?::jsonb) RETURNING id",
        (f"bill:{marker}", [rid], json.dumps({"action": "restore", "to_status": "fetched"}))
    ).fetchone()["id"]
    audit.apply_finding(conn, fid, "approve", "ops@example.com")
    row = _get(conn, rid)
    assert (row["status"], row["classification"]) == ("fetched", "invoice")
    assert "filing audit" in row["intake_note"]
    conn.commit()


def test_rejecting_a_new_vendor_folder_drops_the_proposed_entry(conn, marker):
    import folder_registry as reg
    import step5_audit as audit
    vendor = f"Carrow Risk {marker}"
    reg.record(conn, vendor, "Brokerage One", source="filing")
    fid = conn.execute(
        "INSERT INTO filing_audit_findings (fingerprint, kind, vendor_key, summary, proposal) "
        "VALUES (?, 'new_vendor', ?, 's', ?::jsonb) RETURNING id",
        (f"new_vendor:{marker}", f"carrow risk {marker}",
         json.dumps({"action": "confirm_folder", "vendor_name": vendor, "folder": "Brokerage One"}))
    ).fetchone()["id"]
    audit.apply_finding(conn, fid, "reject", "ops@example.com")
    assert reg.lookup(reg.load_registry(conn), vendor) is None
    conn.commit()
