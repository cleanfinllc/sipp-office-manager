"""Guards against the cross-DB table-duplication class of bug.

After the v2 consolidation, `db/schema_postgres.sql`:
  1. defines every table exactly once, and
  2. is applied section-scoped (each section -> exactly one owner DB), so each
     table lives in exactly one database.

These tests also assert that the Analyst-mode table->alias map in
`core/data_analyst.py` agrees with the schema's section ownership, so the four
layers (schema / scoped apply / analyst alias / code) cannot silently diverge
again.
"""
from __future__ import annotations

import re
from pathlib import Path

from db.apply_schema import split_schema_by_db, table_owner_map

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "db" / "schema_postgres.sql"

# Analyst alias -> physical database name
ALIAS_DB = {
    "om": "om_db",
    "ar": "ar_db",
    "ap": "ap_db",
    "office_manager": "office_manager_db",
    "finance": "finance_db",
}


def test_no_table_defined_twice():
    text = SCHEMA.read_text()
    names = re.findall(r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)", text)
    dupes = sorted({n for n in names if names.count(n) > 1})
    assert not dupes, f"tables defined more than once in schema_postgres.sql: {dupes}"


def test_every_table_has_exactly_one_owner_db():
    owners = table_owner_map()
    # nothing should fall into the preamble/"ALL" bucket
    shared = [t for t, db in owners.items() if db == "ALL"]
    assert not shared, f"tables not scoped to a single DB (in preamble): {shared}"


def test_v2_tables_owned_by_spec_database():
    owners = table_owner_map()
    expected = {
        # om_db
        "ppa_rate_schedule": "om_db", "billing_adjustments": "om_db",
        "tariff_schedule": "om_db", "dispatch_recommendation": "om_db",
        "market_price_daily": "om_db", "storage_registry": "om_db",
        "bess_daily_summary": "om_db", "pm_schedule": "om_db",
        "performance_kpi_daily": "om_db", "alert_correlation_log": "om_db",
        "inverter_cf_daily": "om_db",
        # office_manager_db
        "budget": "office_manager_db", "cost_allocation_rules": "office_manager_db",
        "contracts": "office_manager_db", "report_packs": "office_manager_db",
        "bess_scenarios": "office_manager_db",
        # finance_db
        "depreciation_schedule": "finance_db", "environmental_assets": "finance_db",
        "rec_ledger": "finance_db", "debt_instruments": "finance_db",
        "dscr_results": "finance_db",
        # ap_db
        "po_register": "ap_db", "po_match": "ap_db", "payment_runs": "ap_db",
    }
    for table, db in expected.items():
        assert owners.get(table) == db, (
            f"{table} owned by {owners.get(table)}, expected {db}")


def test_analyst_aliases_match_schema_ownership():
    """Every table listed in data_analyst._MODULE_TABLES must physically live in
    the database its alias points at."""
    from core.data_analyst import _MODULE_TABLES

    owners = table_owner_map()
    mismatches = []
    for alias, tables in _MODULE_TABLES.items():
        want_db = ALIAS_DB[alias]
        for t in tables:
            owner = owners.get(t)
            if owner is not None and owner != want_db:
                mismatches.append(f"{alias}.{t} -> schema owner {owner}")
    assert not mismatches, "analyst alias disagrees with schema ownership: " + "; ".join(mismatches)


def test_scoped_split_covers_all_tables_once():
    """The per-DB split must contain each table's CREATE exactly once across all
    databases (no table created in two DBs)."""
    per_db = split_schema_by_db()
    seen: dict[str, str] = {}
    for db, sql in per_db.items():
        for t in re.findall(r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)", sql):
            assert t not in seen, f"{t} created in both {seen[t]} and {db}"
            seen[t] = db
