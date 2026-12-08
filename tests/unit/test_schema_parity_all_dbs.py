"""Schema-parity guard, generalised over all five databases.

tests/unit/test_finance_schema_parity.py covers finance_db deeply (it knows the
finance-specific legacy dispositions). This guard is the *general* one: it folds
ANY chain's migration final-state and asserts it is a subset of that DB's
canonical schema file (db/schema/schema_<db>.sql). A migration-only table or
column in any of the five chains therefore fails the build, not just finance.

   canonical ⊇ migration-final-state

The canonical split files are generated from db/schema_postgres.sql by
scripts/split_schema.py and applied by docker/init-db.sh on an empty volume;
they are the authoritative DDL per CLAUDE.md. The reverse direction (schemas
with tables the migrations never created) is legitimate — a schema-file-built
DB can hold tables added directly to the canonical SQL — and is deliberately
not asserted here.

The same canonical parser as scripts/verify_migration_state.py is used so the
drift checker and the build guard can never disagree on what a schema file says.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from scripts.verify_migration_state import _canonical_tables, _DO_ALTER_RE  # noqa: E402

SCHEMA_DIR = ROOT / "db" / "schema"
MIGRATIONS = ROOT / "migrations"

ALL_DBS = ["om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"]

# ─────────────────────────────────────────────────────────────────────────────
# Generic migration-chain folding
# ─────────────────────────────────────────────────────────────────────────────
# Handles the shapes actually used across the chains:
#   op.create_table("t", sa.Column("c", ...), ...)
#   op.execute("CREATE TABLE IF NOT EXISTS t (c TYPE, ...)")
#   op.add_column("t", sa.Column("c", ...))
#   op.create_index("ix", "t", [...])   (no columns to track)
#   _add("t", "c", "ddl") / _rename_all(...)   (finance 0004/0003 helpers; the
#       _rename_all project_co mapping is applied like the finance test does)
_CREATE_TABLE_RE = re.compile(
    r"CREATE TABLE IF NOT EXISTS\s+([a-z_][a-z0-9_]*)\s*\((.*?)\)\s*;",
    re.IGNORECASE | re.DOTALL,
)
_COLUMN_DEF_RE = re.compile(
    r"^\s*([a-z_][a-z0-9_]*)\s+[A-Za-z_][A-Za-z0-9_.()\"']*",
    re.MULTILINE,
)

# Columns/tables exempted from strict parity per DB. Only add an entry when the
# migration genuinely cannot reconcile the canonical shape AND the divergence is
# documented. Entries silence a real gap — the finance test lists the pattern.
LEGACY_EXEMPTIONS: dict[str, dict] = {
    # finance is guarded deeply by test_finance_schema_parity.py; the general
    # guard re-asserts its subset minus the dispositions finance documents.
    "finance_db": {
        "tables": {"te_allocations", "te_capital_accounts", "dscr_results"},
        "columns": {
            "tax_equity_partnerships": {"id", "flip_date"},
            "sale_leasebacks": {"id", "lease_payment_monthly", "lease_term_years"},
            "slb_schedule": {"payment_date", "payment_amount", "principal_portion",
                             "interest_portion", "remaining_balance"},
        },
    },
}


def _call_literal(call: ast.Call, i: int) -> str | None:
    if i < len(call.args) and isinstance(call.args[i], ast.Constant):
        return call.args[i].value
    return None


_DROP_TABLE_RE = re.compile(
    r"DROP TABLE IF EXISTS\s+([a-z_][a-z0-9_]*)",
    re.IGNORECASE,
)
_RENAME_COLUMN_RE = re.compile(
    r"ALTER TABLE\s+([a-z_][a-z0-9_]*)\s+RENAME COLUMN\s+([a-z_][a-z0-9_]*)\s+TO\s+([a-z_][a-z0-9_]*)",
    re.IGNORECASE,
)


def _fold_chain(db_name: str) -> dict[str, set[str]]:
    """Fold the migration chain into {table: set(columns)} at upgrade head.

    Only the `upgrade()` function body is walked — `downgrade()` DROPs are the
    reverse path and must not erase a table the chain later re-creates. DROPs in
    upgrade (e.g. 0019 dropping market_price_feed, 0006 dropping user_portfolios)
    DO erase earlier-created tables, matching the canonical end state.
    """
    tables: dict[str, set[str]] = {}
    versions = MIGRATIONS / db_name / "versions"
    if not versions.is_dir():
        return tables

    rename_to_project_co = False

    def _ensure(alias: dict, tname: str) -> set[str]:
        return alias.setdefault(tname, set())

    for path in sorted(versions.glob("*.py"), key=lambda p: p.name):
        # Skip our own test file name pattern; only real migration modules.
        if not re.match(r"^\d{4}_", path.stem):
            continue
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue

        upgrade_body: ast.AST | None = None  # type: ignore[assignment]
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade":
                upgrade_body = node
                break
        if upgrade_body is None:
            continue

        for node in ast.walk(upgrade_body):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "create_table":
                tname = _call_literal(node, 0)
                if not tname:
                    continue
                cols = _ensure(tables, tname)
                _collect_sa_columns(node, cols)
            elif isinstance(func, ast.Attribute) and func.attr == "drop_table":
                tname = _call_literal(node, 0)
                if tname:
                    tables.pop(tname, None)
            elif isinstance(func, ast.Attribute) and func.attr == "add_column":
                tname, cname = _call_literal(node, 0), _call_literal(node, 1)
                if tname and cname:
                    _ensure(tables, tname).add(cname)
            elif isinstance(func, ast.Name) and func.id == "_add":
                tname, cname = _call_literal(node, 0), _call_literal(node, 1)
                if tname and cname:
                    _ensure(tables, tname).add(cname)
            elif isinstance(func, ast.Name) and func.id == "_rename_all":
                if _call_literal(node, 0) == "llc_name" and _call_literal(node, 1) == "project_co":
                    rename_to_project_co = True
            elif isinstance(func, ast.Attribute) and func.attr == "execute":
                # Raw SQL inside op.execute("...") — plain string literals only.
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        _fold_raw_sql(arg.value, tables)

    if rename_to_project_co:
        for cols in tables.values():
            if "llc_name" in cols:
                cols.discard("llc_name")
                cols.add("project_co")
    return tables


def _collect_sa_columns(call: ast.Call, cols: set[str]) -> None:
    for sub in ast.walk(call):
        if (isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "Column"):
            name = _call_literal(sub, 0)
            if name:
                cols.add(name)


def _fold_raw_sql(sql: str, tables: dict[str, set[str]]) -> None:
    for m in _CREATE_TABLE_RE.finditer(sql):
        tname = m.group(1)
        body = m.group(2)
        cols = tables.setdefault(tname, set())
        for cm in _COLUMN_DEF_RE.finditer(body):
            col = cm.group(1)
            if col.upper() in {"CONSTRAINT", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "KEY"}:
                continue
            cols.add(col)
    # ALTER TABLE ... ADD COLUMN inside op.execute (incl. DO $$ blocks)
    for m in _DO_ALTER_RE.finditer(sql):
        tables.setdefault(m.group(1), set()).add(m.group(2))
    # DROP TABLE IF EXISTS ... inside op.execute — removes an earlier-created
    # table from the end state.
    for m in _DROP_TABLE_RE.finditer(sql):
        tables.pop(m.group(1), None)
    # ALTER TABLE ... RENAME COLUMN old TO new — rewrites the set.
    for m in _RENAME_COLUMN_RE.finditer(sql):
        table, old, new = m.group(1), m.group(2), m.group(3)
        cols = tables.get(table)
        if cols and old in cols:
            cols.discard(old)
            cols.add(new)


# ─────────────────────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("db_name", ALL_DBS)
def test_canonical_schema_covers_migration_chain(db_name):
    canonical = _canonical_tables(SCHEMA_DIR / f"schema_{db_name}.sql")
    migration = _fold_chain(db_name)
    exempt = LEGACY_EXEMPTIONS.get(db_name, {"tables": set(), "columns": {}})
    exempt_tables = exempt["tables"]
    exempt_cols = exempt["columns"]

    missing_tables = sorted(set(migration) - exempt_tables - set(canonical))
    assert not missing_tables, (
        f"{db_name} migrations create tables missing from "
        f"db/schema/schema_{db_name}.sql: " + ", ".join(missing_tables)
    )

    problems = []
    for table, cols in sorted(migration.items()):
        if table in exempt_tables:
            continue
        ex_cols = exempt_cols.get(table, set())
        missing_cols = sorted(cols - ex_cols - set(canonical.get(table, ())))
        if missing_cols:
            problems.append(f"{table}: {', '.join(missing_cols)}")
    assert not problems, (
        f"{db_name} migration columns missing from db/schema/schema_{db_name}.sql:\n"
        + "\n".join(problems)
        + "\nAdd the column to db/schema_postgres.sql and re-run scripts/split_schema.py."
    )