"""dashboard_user_prompts.user_id: the live column was TEXT, the schema says INTEGER.

Confirmed live via `scripts/cloud-sql-proxy.py query` against
`information_schema.columns` on both production Cloud SQL and the local DR
copy — both still carry the pre-baseline TEXT column with a leftover
`user_id='_noauth'` sentinel row, because `CREATE TABLE IF NOT EXISTS` is a
no-op against a table that already exists with the wrong type. This is what
crashed `/api/me/prompts` in production: binding a Python int against a TEXT
column raises `UndefinedFunction: operator does not exist: text = integer`.

This is a static, no-database check — same family as
`test_migration_chain_bootstraps.py` — because the DDL sequence itself
(DELETE unconvertible rows, then ALTER COLUMN TYPE ... USING, then ADD
CONSTRAINT) was verified separately against a live Postgres instance inside
an isolated, rolled-back transaction reproducing the exact broken shape.
What a static check can and should pin is the *shape* of the migration:
idempotent, and ordered so the cast can never fail.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = (
    ROOT / "migrations" / "office_manager_db" / "versions"
    / "0013_prompts_user_id_int.py"
)


def _sql_block() -> str:
    src = MIGRATION.read_text(encoding="utf-8")
    _, _, tail = src.partition('_SQL = """')
    sql, _, _ = tail.partition('"""')
    assert sql.strip(), "no _SQL block found in the migration"
    return sql


def test_migration_file_exists_and_is_chained_after_0012():
    assert MIGRATION.exists(), f"missing migration: {MIGRATION.name}"
    src = MIGRATION.read_text(encoding="utf-8")
    assert 'down_revision = "0012_reconcile_schema_file"' in src


def test_revision_id_fits_the_alembic_version_column():
    """`alembic_version.version_num` is VARCHAR(32). The first version of this
    migration used the full descriptive name (43 chars): the upgrade ran the
    DDL successfully and then failed writing its own version stamp with
    StringDataRightTruncation, rolling the whole transaction back — DDL and
    bookkeeping share one transaction, so a stamp that doesn't fit undoes the
    fix it was supposed to record. Every revision file, not just this one,
    needs to respect the same limit."""
    import re

    versions_dir = MIGRATION.parent
    for path in sorted(versions_dir.glob("*.py")):
        src = path.read_text(encoding="utf-8")
        m = re.search(r'^revision\s*=\s*"([^"]+)"', src, re.M)
        assert m, f"{path.name}: no `revision = \"...\"` line found"
        assert len(m.group(1)) <= 32, (
            f"{path.name}: revision id {m.group(1)!r} is "
            f"{len(m.group(1))} chars — alembic_version.version_num is VARCHAR(32)")


def test_guarded_by_a_data_type_check_not_run_unconditionally():
    """Must be a no-op on every database where the column is already integer —
    including every fresh database, which gets INTEGER straight from
    db/schema_postgres.sql — or `upgrade head` would fail there."""
    sql = _sql_block()
    assert "IF EXISTS" in sql
    assert "data_type = 'text'" in sql


def test_bad_rows_are_deleted_before_the_type_cast():
    """DELETE must run before ALTER COLUMN TYPE ... USING, or the cast fails
    on the very rows it exists to route around (e.g. the '_noauth' sentinel,
    which is not numeric)."""
    sql = _sql_block()
    delete_pos = sql.find("DELETE FROM dashboard_user_prompts")
    alter_pos = sql.find("ALTER COLUMN user_id TYPE INTEGER")
    assert delete_pos != -1, "no DELETE guard for unconvertible rows"
    assert alter_pos != -1, "no ALTER COLUMN TYPE statement"
    assert delete_pos < alter_pos, "DELETE must run before the type cast"


def test_type_cast_uses_an_explicit_using_clause():
    sql = _sql_block()
    assert "USING user_id::integer" in sql


def test_foreign_key_matches_the_schema_file():
    """The FK the schema file has always declared — never present live
    because Postgres refuses a text-to-integer FK, so this table had none."""
    sql = _sql_block()
    assert "REFERENCES dashboard_users(id) ON DELETE CASCADE" in sql
    assert "ADD CONSTRAINT" in sql


def test_downgrade_is_a_deliberate_no_op():
    """Reverting to TEXT would reintroduce the defect, not restore a state
    worth having — same forward-only doctrine as 0012_reconcile_schema_file."""
    src = MIGRATION.read_text(encoding="utf-8")
    _, _, downgrade_body = src.partition("def downgrade()")
    assert "pass" in downgrade_body
