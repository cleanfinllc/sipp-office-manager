"""Schema-parity guard: finance_db migrations must stay in lockstep with canonical DDL.

The finance_db schema is declared in TWO places that historically disagreed:

  - migrations/finance_db/versions/*.py  (alembic chain; 0004 is additive-only)
  - db/schema/schema_finance_db.sql      (canonical split of db/schema_postgres.sql,
                                          which CLAUDE.md brands as the authoritative DDL)

0001_baseline.py encodes the LEGACY shape (llc_name, slb_schedule payment_* columns,
te_allocations / te_capital_accounts / dscr_results with the v1 shapes). 0002/0003/0004
converge on the CANONICAL shape (rename llc_name->project_co, additive canonical
columns). A schema-file-built DB (`docker/init-db.sh` mounts the split schema and
never runs alembic) only ever sees the canonical shape, so the END STATE of the
migration chain must be a strict subset of `db/schema/schema_finance_db.sql`.

This test asserts that subset — with the documented legacy-only dispositions
exempted — so a future migration that adds a canonical-direction table/column
without updating the schema file fails the build. This is the guard that would
have caught the security_deposit / rent_escalator_pct / note_text / notes_text
gap (Phase 1.8 of the PR #88/89/90 remediation).

Legacy dispositions (the divergences found in 1.8):

  - LEGACY_SHAPE_TABLES    — tables whose 0001 shape differs structurally and that
                             no migration reconciles; only table-name parity applies
                             (canonical file is the source of truth).
  - LEGACY_ONLY_COLUMNS    — 0001 columns the canonical schema deliberately did not
                             adopt, with the canonical substitute noted:
                             tax_equity_partnerships.id -> partnership_id,
                             tax_equity_partnerships.flip_date -> target_flip_date,
                             sale_leasebacks.id -> slb_id,
                             sale_leasebacks.lease_payment_monthly -> base_rent_monthly,
                             sale_leasebacks.lease_term_years -> term_years.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
MIGRATIONS = ROOT / "migrations" / "finance_db" / "versions"
CANONICAL = ROOT / "db" / "schema" / "schema_finance_db.sql"

# Tables whose 0001 legacy shape differs structurally from the canonical file and
# that NO migration reconciles. Only table-name (not column) parity is enforced.
#
# `slb_schedule` and `covenants` USED to be here. They are not any more:
# 0005_slb_covenants_reconcile adds the canonical columns to both, so their
# columns are now enforced like everything else. Adding a table to this set
# silences a real divergence — do it only when a migration genuinely cannot
# reconcile the shape, and say why.
LEGACY_SHAPE_TABLES = {
    "te_allocations",
    "te_capital_accounts",
    "dscr_results",
}

# Columns 0001 declared that the canonical schema deliberately did not adopt.
# Exempt from strict column parity; the canonical substitute is in the docstring.
LEGACY_ONLY_COLUMNS = {
    "tax_equity_partnerships": {"id", "flip_date"},
    "sale_leasebacks": {"id", "lease_payment_monthly", "lease_term_years"},
    # slb_schedule's 0001 shape, superseded by the canonical columns that
    # 0005 adds alongside them (payment_date -> due_date, payment_amount ->
    # rent_due, principal_portion -> principal_component, interest_portion ->
    # interest_component, remaining_balance dropped). 0005 backfills them.
    "slb_schedule": {"payment_date", "payment_amount", "principal_portion",
                     "interest_portion", "remaining_balance"},
}


def _call_literal(call: ast.Call, i: int) -> str | None:
    """Return the i-th positional arg of an ast.Call if it is a plain string literal."""
    if i < len(call.args) and isinstance(call.args[i], ast.Constant):
        return call.args[i].value
    return None


def _column_names_in_create_table(call: ast.Call) -> list[str]:
    """Collect sa.Column("name", ...) literals nested inside an op.create_table call."""
    names = []
    for node in ast.walk(call):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "Column"
        ):
            name = _call_literal(node, 0)
            if name:
                names.append(name)
    return names


def _migration_final_state() -> dict[str, set[str]]:
    """Fold the finance_db migration chain (0001..0004) into {table: set(columns)}."""
    tables: dict[str, set[str]] = {}
    rename_to_project_co = False
    for path in sorted(MIGRATIONS.glob("*.py"), key=lambda p: p.name):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            # op.create_table("name", sa.Column(...), ...)
            if isinstance(func, ast.Attribute) and func.attr == "create_table":
                tname = _call_literal(node, 0)
                if tname:
                    tables.setdefault(tname, set()).update(_column_names_in_create_table(node))
            # _add("table", "column", ddl) — the 0004 additive helper
            elif isinstance(func, ast.Name) and func.id == "_add":
                tname, cname = _call_literal(node, 0), _call_literal(node, 1)
                if tname and cname:
                    tables.setdefault(tname, set()).add(cname)
            # _rename_all("llc_name", "project_co") — 0003
            elif isinstance(func, ast.Name) and func.id == "_rename_all":
                if _call_literal(node, 0) == "llc_name" and _call_literal(node, 1) == "project_co":
                    rename_to_project_co = True
    if rename_to_project_co:
        for cols in tables.values():
            if "llc_name" in cols:
                cols.discard("llc_name")
                cols.add("project_co")
    return tables


def _canonical_tables() -> dict[str, set[str]]:
    """Parse db/schema/schema_finance_db.sql into {table: set(columns)}."""
    tables: dict[str, set[str]] = {}
    cur_table: str | None = None
    for raw in CANONICAL.read_text().splitlines():
        line = raw.strip()
        m = re.match(r"CREATE TABLE IF NOT EXISTS (\w+) \(", line)
        if m:
            cur_table = m.group(1)
            tables.setdefault(cur_table, set())
            continue
        if cur_table is None:
            continue
        m = re.match(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)\b", line)
        if m:
            tables.setdefault(m.group(1), set()).add(m.group(2))
            continue
        if line.startswith(")"):
            cur_table = None
            continue
        if line.startswith(("CONSTRAINT", "UNIQUE", "PRIMARY", "CHECK", "FOREIGN", "KEY")):
            continue
        m = re.match(r"([A-Za-z_]\w*)", line)
        if m:
            tables[cur_table].add(m.group(1))
    return tables


def test_every_migration_table_exists_in_canonical_schema():
    canonical = _canonical_tables()
    migration_tables = _migration_final_state()
    missing = sorted(set(migration_tables) - set(canonical))
    assert not missing, (
        "finance_db migrations create tables missing from "
        "db/schema/schema_finance_db.sql: " + ", ".join(missing)
    )


def test_every_migration_column_exists_in_canonical_schema():
    canonical = _canonical_tables()
    migration_tables = _migration_final_state()
    problems = []
    for table, cols in sorted(migration_tables.items()):
        if table in LEGACY_SHAPE_TABLES:
            continue
        exempt = LEGACY_ONLY_COLUMNS.get(table, set())
        missing = sorted(cols - exempt - set(canonical.get(table, ())))
        if missing:
            problems.append(f"{table}: {', '.join(missing)}")
    assert not problems, (
        "finance_db migration columns missing from db/schema/schema_finance_db.sql:\n"
        + "\n".join(problems)
        + "\nAdd the column to db/schema_postgres.sql and re-run scripts/split_schema.py."
    )