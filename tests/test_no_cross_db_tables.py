"""Guard: every owned table exists ONLY in its home database.

Added 2026-06-12 after tests/seed-test-data.py was found to have created all
tables in all four databases (and could TRUNCATE production via --reset).
Skips gracefully when the local Docker Postgres is unavailable.

**Widened 2026-08-12 from a hand-written list to a DERIVED one.** The original
named 11 tables across 4 databases and passed for months while the cluster held
**92 misplaced table instances** — om_db carrying `fact_*` and `dim_llc`, ar_db
carrying `ap_scan_log`, office_manager_db carrying the finance tables, and so
on, all left by the pre-`apply_schema.py` wholesale apply. None of the 92 was in
the list, so the guard was green throughout. Same failure as the hand-written
mail-consumer list that went stale the moment new callers landed: a guard over
a literal set only ever checks what someone remembered to type.

Ownership now comes from `db.apply_schema.table_owner_map()` — the same section
headers in `db/schema_postgres.sql` that decide where each table is CREATED —
so a new table is covered the moment it is declared, and the guard cannot
disagree with the thing that builds the schema.

`scripts/drop-misplaced-tables.py` is the remediation (dry run by default, and
it refuses to drop anything holding rows its home database lacks).
"""
import pytest

# Every database in the cluster, including finance — the original list omitted
# it, so office_manager_db's stray copies of the finance tables were invisible.
DBS = ("ar", "ap", "om", "office_manager", "finance")

#: `alembic_version` legitimately exists in every database — it is per-DB
#: migration bookkeeping, not an owned application table.
NEVER_OWNED = {"alembic_version"}

#: connection key -> physical database name, as db/connection.py maps them.
_DB_NAME = {
    "ar": "ar_db", "ap": "ap_db", "om": "om_db",
    "office_manager": "office_manager_db", "finance": "finance_db",
}


def _tables(db):
    from db.connection import get_connection
    with get_connection(db) as conn:
        rows = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
    return {r["tablename"] for r in rows}


def _owner_map():
    """table -> owning physical database, derived from schema_postgres.sql."""
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from db.apply_schema import table_owner_map
    return table_owner_map()


def test_the_owner_map_is_not_empty():
    """The guard below is vacuous if ownership cannot be derived — a parser
    change that returned {} would make every assertion trivially pass."""
    owners = _owner_map()
    assert len(owners) > 50, f"owner map looks broken: {len(owners)} tables"


def test_owned_tables_exist_only_in_home_db():
    owners = _owner_map()
    try:
        existing = {db: _tables(db) for db in DBS}
    except Exception as e:
        pytest.skip(f"DB unavailable: {e}")

    misplaced = []
    for key in DBS:
        physical = _DB_NAME[key]
        for t in existing[key]:
            if t in NEVER_OWNED:
                continue
            home = owners.get(t)
            if home and home != physical:
                misplaced.append(f"{physical}.{t} (belongs to {home})")

    assert not misplaced, (
        f"{len(misplaced)} table(s) outside their home database:\n  "
        + "\n  ".join(sorted(misplaced))
        + "\nRemediate with: python3 scripts/drop-misplaced-tables.py --apply"
    )
