"""Migration 0026: qbo_txn_id back-fill from notes, exact unique key, no deletes."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "om_db" / "versions" / "0026_invoice_history_qbo_key.py"
SCHEMA = (ROOT / "db" / "schema_postgres.sql").read_text()
SRC = MIGRATION.read_text()


def test_chain_position():
    assert 'down_revision = "0025_incident_evidence"' in SRC
    assert 'revision = "0026_invoice_history_qbo_key"' in SRC


def test_backfills_the_id_from_notes_with_the_pattern_the_scripts_write():
    m = re.search(r"substring\(notes from '([^']+)'\)", SRC)
    assert m, "migration must back-fill qbo_txn_id from notes"
    # the shape fetch-qbo-costs has always written: 'QBO txn id qbo:<id>'
    assert re.search(m.group(1), "QBO txn id qbo:12").group(1) == "12"
    assert re.search(m.group(1), "QBO txn id qbo:123").group(1) == "123"


def test_never_deletes_ledger_rows():
    assert not re.search(r"\bDELETE\s+FROM\b", SRC, re.I)


def test_unique_index_is_in_both_the_migration_and_the_canonical_schema():
    for text in (SRC, SCHEMA):
        assert "ux_invoice_history_qbo" in text
        assert "(qbo_txn_id, project_co, cost_type, qbo_line_key)" in text
    for table in ("invoice_scan_log", "invoice_issues"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in SRC
        assert f"CREATE TABLE IF NOT EXISTS {table}" in SCHEMA
