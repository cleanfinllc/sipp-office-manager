#!/usr/bin/env python3
"""
Split the monolithic db/schema_postgres.sql into per-database files.

The monolithic schema uses section comments like:
    -- ===== OM MANAGER TABLES =====================================================
    -- ===== AR CHECKER TABLES =====================================================
    -- ===== AP CHECKER TABLES =====================================================
    -- ===== OFFICE MANAGER TABLES =================================================
    -- ===== FINANCE_DB TABLES (5th database — apply to finance_db) =================

    And sub-sections annotated with their home DB in parentheses, e.g.:
    -- ===== V2 STORAGE TABLES (om_db) ==============================================
    -- ===== V2 AP EXTENSIONS (ap_db) ===============================================

This script classifies each statement block into its home database and writes
5 files under db/schema/:
    schema_om_db.sql
    schema_ar_db.sql
    schema_ap_db.sql
    schema_office_manager_db.sql
    schema_finance_db.sql

Re-run after editing db/schema_postgres.sql.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "db" / "schema_postgres.sql"
OUTDIR = ROOT / "db" / "schema"

# Routing logic lives in db/apply_schema.py (the production owner). import
# means the splitter and the runtime applier can never disagree about which
# database owns a section — the disagreement that silently mis-filed three
# om_db tables into schema_office_manager_db.sql (each had REFERENCES
# site_registry and could never be created there).
sys.path.insert(0, str(ROOT))
from db.apply_schema import _db_for_title, ALL_DBS  # noqa: E402

OUTPUT_FILES = {
    "om_db": "schema_om_db.sql",
    "ar_db": "schema_ar_db.sql",
    "ap_db": "schema_ap_db.sql",
    "office_manager_db": "schema_office_manager_db.sql",
    "finance_db": "schema_finance_db.sql",
}

# Major section markers → DB (subset of _db_for_title's v1 title mapping, kept
# here only to disambiguate the section headers that carry no (xxx_db) tag in
# the v1 title form; _db_for_title is the authority for tagged headers).
MAJOR_SECTIONS = {
    "OM MANAGER TABLES": "om_db",
    "AR CHECKER TABLES": "ar_db",
    "AP CHECKER TABLES": "ap_db",
    "OFFICE MANAGER TABLES": "office_manager_db",
    "FINANCE_DB TABLES": "finance_db",
}

# Generic section header
SECTION_HEADER_PATTERN = re.compile(r"-- ===== (.+) =====+\s*$")

# V2 divider (not a DB section itself)
V2_DIVIDER = "V2 TABLES"


def _classify_section(title: str, current_db: str) -> str:
    """Determine which DB a section belongs to.

    Uses db/apply_schema._db_for_title as the single authority: it matches the
    ``(xxx_db)`` tag with ``\\b`` (not ``\\)``) so a header like
    ``-- ===== V2 INSPECTION FINDINGS (om_db — deferred G4 scaffold) =====``
    still resolves, and falls back to the curated v1 titles.
    """
    # Check major sections first (v1 headers carry no (xxx_db) tag).
    for keyword, db in MAJOR_SECTIONS.items():
        if keyword in title:
            return db

    # Authority: db/apply_schema._db_for_title handles (xxx_db) tags.
    resolved = _db_for_title(title)
    if resolved is not None:
        return resolved

    # Otherwise inherit current DB
    return current_db


def split_schema():
    if not SOURCE.exists():
        print(f"ERROR: {SOURCE} not found", file=sys.stderr)
        sys.exit(1)

    # Invariant: every database the routing authority knows must have an output
    # file, and no output file may be silently orphaned.
    missing = sorted(set(ALL_DBS) - set(OUTPUT_FILES))
    extra = sorted(set(OUTPUT_FILES) - set(ALL_DBS))
    if missing or extra:
        print(
            "ERROR: OUTPUT_FILES and db.apply_schema.ALL_DBS disagree:\n"
            f"  missing: {missing}\n  extra: {extra}",
            file=sys.stderr,
        )
        sys.exit(1)

    OUTDIR.mkdir(parents=True, exist_ok=True)

    lines = SOURCE.read_text(encoding="utf-8").splitlines(keepends=True)

    # State
    current_db = "om_db"  # default
    buffers: dict[str, list[str]] = {db: [] for db in OUTPUT_FILES}

    # We process line-by-line, but accumulate multi-line SQL statements
    # (CREATE TABLE, DO $$, CREATE FUNCTION, CREATE INDEX, INSERT, ALTER, etc.)
    # A statement ends when we see a line ending with ';' at the top level,
    # or when a $$ block ends with $$; or $$ LANGUAGE plpgsql;

    i = 0
    n = len(lines)
    pending_lines: list[str] = []

    def flush():
        """Flush pending lines to the current DB's buffer."""
        if pending_lines:
            buffers[current_db].extend(pending_lines)
            pending_lines.clear()

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Check for section headers
        header_match = SECTION_HEADER_PATTERN.match(stripped)
        if header_match:
            title = header_match.group(1)
            if title == V2_DIVIDER or "V2 TABLES" in title:
                # This is just a divider, flush and continue with current DB
                flush()
                buffers[current_db].append(line)
                i += 1
                continue

            new_db = _classify_section(title, current_db)
            if new_db != current_db:
                flush()
            current_db = new_db
            pending_lines.append(line)
            i += 1
            continue

        # Top-level comment lines that aren't section headers
        if stripped.startswith("--"):
            pending_lines.append(line)
            i += 1
            continue

        # Empty lines
        if not stripped:
            pending_lines.append(line)
            i += 1
            continue

        # SQL statement lines — accumulate until statement terminator
        pending_lines.append(line)

        # Check if this line ends a statement
        # DO $$ ... END $$; blocks
        if "$$" in line:
            # Could be start, middle, or end of a $$ block
            # Count $$ occurrences to track block state
            dollar_count = line.count("$$")
            if dollar_count >= 2 and stripped.endswith(";"):
                # Single-line $$ block like: DO $$ BEGIN ... END $$;
                pass
            elif dollar_count >= 1:
                # Multi-line $$ block — consume until closing $$
                depth = dollar_count % 2  # 1 means we're inside a block
                while depth > 0 and i + 1 < n:
                    i += 1
                    next_line = lines[i]
                    pending_lines.append(next_line)
                    depth += next_line.count("$$")
                    depth %= 2
                    if depth == 0 and next_line.strip().endswith(";"):
                        break
        elif stripped.endswith(";"):
            # Normal statement terminator
            pass

        i += 1

    # Flush any remaining
    flush()

    # Write output files
    for db, filename in OUTPUT_FILES.items():
        outpath = OUTDIR / filename
        content = "".join(buffers[db])

        # Add header
        header = f"""-- Auto-generated by scripts/split_schema.py — DO NOT EDIT MANUALLY
-- Source: db/schema_postgres.sql
-- Home database: {db}
-- ============================================================================
\n"""

        outpath.write_text(header + content, encoding="utf-8")
        stmt_count = content.count(";")
        print(f"  {filename}: {stmt_count} statements, {len(content)} bytes")


if __name__ == "__main__":
    print("Splitting schema_postgres.sql into per-database files...")
    split_schema()
    print("Done. Files written to db/schema/")