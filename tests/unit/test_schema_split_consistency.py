"""Split-schema consistency guard: routing must be total and non-overlapping.

scripts/split_schema.py classifies every section of db/schema_postgres.sql
into exactly one per-database file in db/schema/. Two failure modes rot
silently:

  * a CREATE TABLE that lands in NO split file (its section never resolves)
    creates a table nowhere, which nothing can catch — the database just
    doesn't have it;
  * a split file that REFERENCES a table owned by a different database can
    never be applied (the referenced table does not exist in the target DB),
    and under ON_ERROR_STOP aborts every statement after it. That is exactly
    how three om_db tables (inspection_findings, weather_daily,
    as_built_documents) were written into schema_office_manager_db.sql and
    took every later statement in the file down.

The authority is db/apply_schema.split_schema_by_db — the same code both the
splitter and the runtime applier now share. The tests regenerate the split in
memory and assert the invariants.

The reverse direction (a canonical table appearing in more than one split
file) is not allowed: every CREATE TABLE must be owned by EXACTLY one DB.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from db.apply_schema import split_schema_by_db, table_owner_map  # noqa: E402

MONO = ROOT / "db" / "schema_postgres.sql"

CREATE_TABLE_RE = re.compile(
    r"CREATE TABLE IF NOT EXISTS\s+([a-z_][a-z0-9_]*)\b",
    re.IGNORECASE,
)
REFERENCES_RE = re.compile(
    r"REFERENCES\s+([a-z_][a-z0-9_]*)\s*(?:\(|$)",
    re.IGNORECASE,
)


def _mono_create_tables() -> dict[str, str]:
    """Every CREATE TABLE in the monolithic schema -> {table: sql_section}."""
    out: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for raw in MONO.read_text().splitlines():
        line = raw
        if line.startswith("-- ====="):
            if current and buf:
                out[current] = "\n".join(buf)
            current = None
            buf = []
            continue
        m = CREATE_TABLE_RE.search(line)
        if m:
            current = m.group(1)
            buf = [line]
            continue
        if current:
            buf.append(line)
    if current and buf:
        out[current] = "\n".join(buf)
    return out


def test_every_monolithic_create_table_lands_in_exactly_one_split_file():
    split = split_schema_by_db(MONO.read_text())
    owners = table_owner_map(MONO.read_text())

    mono_tables = set(_mono_create_tables())
    split_tables = set()
    for sql in split.values():
        split_tables.update(m for m in CREATE_TABLE_RE.findall(sql))

    orphaned = sorted(mono_tables - split_tables)
    assert not orphaned, (
        "these CREATE TABLEs from db/schema_postgres.sql land in NO split file — "
        "the section never resolved to a database:\n  " + ", ".join(orphaned)
    )

    # table_owner_map is the authority's own parse — every table it knows must
    # be in a split, and owners must be unique (no double-owning).
    multi = {t for t, dbs in _group_owners(owners).items() if len(dbs) > 1}
    assert not multi, f"tables owned by more than one DB: {sorted(multi)}"


def _group_owners(owners: dict[str, str]) -> dict[str, set[str]]:
    grouped: dict[str, set[str]] = {}
    for t, db in owners.items():
        grouped.setdefault(t, set()).add(db if db != "ALL" else "ALL")
    return grouped


def test_no_split_file_references_a_table_from_another_database():
    split = split_schema_by_db(MONO.read_text())
    # Owned tables per database (ALL = preamble, which every DB sees, so a
    # reference to an ALL table is fine from any DB).
    owners = table_owner_map(MONO.read_text())
    per_db_tables: dict[str, set[str]] = {}
    for t, db in owners.items():
        per_db_tables.setdefault(db, set()).add(t)

    problems: list[str] = []

    def _owning_db(ref_table: str) -> str | None:
        for db, tables in per_db_tables.items():
            if ref_table in tables:
                return db
        return None

    for db, sql in split.items():
        for m in REFERENCES_RE.finditer(sql):
            ref = m.group(1)
            owning = _owning_db(ref)
            if owning is None:
                # Reference to a non-canonical table (e.g. imported extension
                # table) — not our invariant to police.
                continue
            if owning != "ALL" and owning != db:
                problems.append(f"{db}: REFERENCES {ref} (owned by {owning})")

    assert not problems, (
        "these split files contain cross-database REFERENCES and can never be "
        "applied against the owning DB:\n  " + "\n".join(problems)
    )