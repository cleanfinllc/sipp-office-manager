"""`llm_audit_log`'s owner FKs must CASCADE, never SET NULL.

The table declares

    CONSTRAINT chk_llm_audit_log_owner
        CHECK (run_id IS NOT NULL OR routing_log_id IS NOT NULL)

so a row must always name an owner. Combining that with `ON DELETE SET NULL`
makes deleting an owner impossible: Postgres nulls the FK, the CHECK rejects the
resulting row, and the whole DELETE aborts —

    psycopg2.errors.CheckViolation: new row for relation "llm_audit_log"
    violates check constraint "chk_llm_audit_log_owner"

Every supervisor-reviewed run has such an audit row, so `DELETE
/api/runs/delete/<id>` failed for essentially every real run. It stayed hidden
because `llm_audit_log` had never been created on the live database.

This is a static guard on the DDL because the failure needs three things to
coincide (the table deployed, an audit row present, an owner deleted) and any
environment missing one of them reports green.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = [ROOT / "db" / "schema_postgres.sql",
           ROOT / "db" / "schema" / "schema_office_manager_db.sql"]
MIGRATIONS = ROOT / "migrations" / "office_manager_db" / "versions"

TABLE_RE = re.compile(
    r"CREATE TABLE IF NOT EXISTS llm_audit_log \((.*?)\n\);", re.S)


def _table_body(path: Path) -> str:
    m = TABLE_RE.search(path.read_text())
    assert m, f"llm_audit_log definition not found in {path}"
    return m.group(1)


@pytest.mark.parametrize("path", SCHEMAS, ids=lambda p: p.name)
def test_owner_fks_cascade_in_schema(path):
    body = _table_body(path)
    for column in ("run_id", "routing_log_id"):
        line = next(ln for ln in body.splitlines()
                    if ln.strip().startswith(column))
        assert "ON DELETE CASCADE" in line, (
            f"{path.name}: {column} must be ON DELETE CASCADE — with the owner "
            f"CHECK in place, SET NULL makes deleting the owner impossible.\n"
            f"  {line.strip()}")
        assert "ON DELETE SET NULL" not in line


@pytest.mark.parametrize("path", SCHEMAS, ids=lambda p: p.name)
def test_owner_check_constraint_still_present(path):
    """The CASCADE is only correct BECAUSE the CHECK is there. If the CHECK is
    ever dropped, revisit whether orphaned audit rows should survive."""
    assert "chk_llm_audit_log_owner" in _table_body(path)


def test_a_migration_repairs_databases_built_by_0009():
    """0009 shipped SET NULL, so fixing the schema file is not enough — an
    already-migrated database needs the constraint rebuilt."""
    texts = [p.read_text() for p in MIGRATIONS.glob("*.py")]
    repairs = [t for t in texts
               if "llm_audit_log" in t and "CASCADE" in t and "DROP CONSTRAINT" in t]
    assert repairs, (
        "no migration rebuilds llm_audit_log's owner FKs with CASCADE — "
        "databases created by 0009_llm_audit_ae_query_log still cannot delete "
        "a run")
