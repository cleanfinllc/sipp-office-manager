"""qbo_payee_types and the PDF supersede step against a REAL Postgres.

A fake connection cannot show that the upsert's ``WHERE decided_by <> 'human'``
really keeps a person's verdict, or that the supersede UPDATE is valid SQL.
TEMP tables shadow the real ones on this connection, so nothing persists.
"""
from __future__ import annotations

import pytest


def _db_reason() -> str:
    try:
        from db.connection import get_connection
        with get_connection("om") as c:
            c.execute("SELECT 1")
        return ""
    except Exception as exc:  # pragma: no cover - environment gate
        return f"om database unreachable: {exc}"


pytestmark = pytest.mark.skipif(bool(_db_reason()), reason=_db_reason() or "n/a")

COST_TYPES = ["Panel Washing", "O&M / Service"]


@pytest.fixture()
def conn():
    from db.connection import get_connection
    c = get_connection("om")
    c.execute("""CREATE TEMP TABLE qbo_payee_types (
        payee_type_id SERIAL PRIMARY KEY, vendor TEXT NOT NULL, account TEXT NOT NULL,
        cost_type TEXT NOT NULL, confidence DOUBLE PRECISION, reason TEXT,
        decided_by TEXT NOT NULL DEFAULT 'llm', status TEXT NOT NULL DEFAULT 'review',
        prompt_hash TEXT, created_at TIMESTAMPTZ DEFAULT now(),
        updated_at TIMESTAMPTZ DEFAULT now(), UNIQUE (vendor, account))""")
    c.execute("""CREATE TEMP TABLE invoice_history (
        invoice_id SERIAL PRIMARY KEY, vendor_name TEXT NOT NULL,
        amount_usd DOUBLE PRECISION NOT NULL, notes TEXT, source TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active')""")
    try:
        yield c
    finally:
        c.rollback()
        c.close()


def _verdict(cost_type, conf=0.95, status="accepted"):
    return {"vendor": "Glint Wash Solar", "account": "Cleaning", "cost_type": cost_type,
            "confidence": conf, "reason": "r", "decided_by": "llm", "status": status}


def test_a_model_verdict_never_overwrites_a_human_one(conn):
    from core import om_qbo_payees as pay
    pay.save_verdicts(conn, [_verdict("O&M / Service")])
    pay.save_verdicts(conn, [_verdict("Panel Washing", 0.5, "review")])
    row = pay.load_verdicts(conn)[("Glint Wash Solar", "Cleaning")]
    assert (row["cost_type"], row["status"]) == ("Panel Washing", "review")  # model updates model

    pay.set_human_verdict(conn, "Glint Wash Solar", "Cleaning", "O&M / Service", COST_TYPES)
    pay.save_verdicts(conn, [_verdict("not_om", 0.99)])
    row = pay.load_verdicts(conn)[("Glint Wash Solar", "Cleaning")]
    assert (row["cost_type"], row["decided_by"]) == ("O&M / Service", "human")


def test_a_human_verdict_must_name_a_real_type(conn):
    from core import om_qbo_payees as pay
    with pytest.raises(ValueError):
        pay.set_human_verdict(conn, "V", "A", "Snow Removal", COST_TYPES)


def test_supersede_zeroes_only_pdf_rows_of_qbo_vendors(conn):
    from core import om_qbo_payees as pay
    for vendor, amt, source in [("Glint Wash Solar", 900.0, "qbo"),
                                ("DG Glint Wash Solar", 350.0, "pdf_scan"),
                                ("Bramble Mow", 200.0, "pdf_scan")]:
        conn.execute("INSERT INTO invoice_history (vendor_name, amount_usd, source) VALUES (?, ?, ?)",
                     (vendor, amt, source))
    done = pay.supersede_pdf_rows(conn, pay.qbo_sourced_vendors(conn), "2026-12-02")
    assert [d["vendor"] for d in done] == ["DG Glint Wash Solar"]
    rows = {r["vendor_name"]: r for r in conn.execute(
        "SELECT vendor_name, amount_usd, status, notes FROM invoice_history").fetchall()}
    assert rows["DG Glint Wash Solar"]["status"] == "superseded"
    assert rows["DG Glint Wash Solar"]["amount_usd"] == 0
    assert "was $350.00" in rows["DG Glint Wash Solar"]["notes"]
    assert rows["Bramble Mow"]["status"] == "active" and rows["Glint Wash Solar"]["amount_usd"] == 900.0
