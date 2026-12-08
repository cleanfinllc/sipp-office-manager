"""Every ``ON CONFLICT`` in runtime code must have a unique index to fire on.

``run_rec_tracker.py`` inserted into ``environmental_assets`` with a bare
``ON CONFLICT DO NOTHING``. The table had only a SERIAL primary key, so the
clause could never conflict and every monthly run appended another identical
row. Nothing raised: ``ON CONFLICT`` against a missing index is only an error
when a column list is named, and a bare ``DO NOTHING`` is silently a no-op.

This test DERIVES both sides -- the conflict targets from the source, the
unique sets from ``db/schema_postgres.sql`` -- so a new upsert cannot ship
without its index. A named target must be covered by some unique set (Postgres
infers the arbiter index when every one of its columns is in the target); a
bare ``ON CONFLICT DO NOTHING`` needs the table to carry any unique set other
than a lone SERIAL key.

``ALLOWED`` holds pre-existing violations, each with a reason. It is a ratchet:
a stale entry (the violation was fixed) fails the test so the list only shrinks.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "db" / "schema_postgres.sql"

_SKIP_DIRS = {"tests", "migrations", ".git", "__pycache__", "node_modules",
              "config", ".claude", "docs", "venv", ".venv"}

# {(relative path, table): reason} -- pre-existing, found by this test.
ALLOWED: dict[tuple[str, str], str] = {}


# ── schema side ─────────────────────────────────────────────────────────────

def _cols(text: str) -> frozenset[str]:
    return frozenset(c.strip().strip('"').lower() for c in text.split(",") if c.strip())


def unique_sets(schema_text: str) -> dict[str, list[frozenset[str]]]:
    """``{table: [unique column sets]}``; lone SERIAL keys are excluded."""
    out: dict[str, list[frozenset[str]]] = {}
    text = re.sub(r"--[^\n]*", "", schema_text)

    for m in re.finditer(
            r"CREATE TABLE IF NOT EXISTS\s+([a-z_0-9]+)\s*\((.*?)\n\)\s*;",
            text, re.IGNORECASE | re.DOTALL):
        table, body = m.group(1).lower(), m.group(2)
        sets = out.setdefault(table, [])
        # Split on top-level commas only.
        depth, cur, parts = 0, "", []
        for ch in body:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(cur)
                cur = ""
            else:
                cur += ch
        parts.append(cur)
        for part in parts:
            part = part.strip()
            mm = re.match(r"(?:CONSTRAINT\s+\w+\s+)?(?:UNIQUE|PRIMARY\s+KEY)\s*\(([^)]*)\)",
                          part, re.IGNORECASE)
            if mm:
                sets.append(_cols(mm.group(1)))
                continue
            col = re.match(r"([a-z_0-9]+)\s+(.*)", part, re.IGNORECASE | re.DOTALL)
            if col:
                rest = col.group(2)
                if re.search(r"\bUNIQUE\b", rest, re.IGNORECASE):
                    sets.append(frozenset({col.group(1).lower()}))
                elif (re.search(r"PRIMARY\s+KEY", rest, re.IGNORECASE)
                      and not re.match(r"(?:BIG)?SERIAL", rest, re.IGNORECASE)):
                    sets.append(frozenset({col.group(1).lower()}))

    for m in re.finditer(
            r"CREATE UNIQUE INDEX(?:\s+IF NOT EXISTS)?\s+\w+\s+ON\s+([a-z_0-9]+)"
            r"\s*(?:USING\s+\w+\s*)?\(([^)]*)\)", text, re.IGNORECASE):
        out.setdefault(m.group(1).lower(), []).append(_cols(m.group(2)))
    for m in re.finditer(
            r"ALTER TABLE\s+([a-z_0-9]+)\s+ADD CONSTRAINT\s+\w+\s+UNIQUE\s*\(([^)]*)\)",
            text, re.IGNORECASE):
        out.setdefault(m.group(1).lower(), []).append(_cols(m.group(2)))
    return out


# ── code side ───────────────────────────────────────────────────────────────

_INSERT = re.compile(r"INSERT\s+INTO\s+([a-z_0-9.]+)", re.IGNORECASE)
_STATEMENT_SPAN = 1500   # characters between INSERT INTO and ON CONFLICT
_CONFLICT = re.compile(r"ON\s+CONFLICT\s*(\(([^)]*)\)|ON\s+CONSTRAINT\s+\w+)?\s*DO\b",
                       re.IGNORECASE)


def conflict_targets(source: str):
    """Yield ``(table, target_columns | None | "constraint")`` per ON CONFLICT."""
    for m in _CONFLICT.finditer(source):
        before = list(_INSERT.finditer(source, 0, m.start()))
        # The INSERT and its ON CONFLICT are one statement; a mention in prose
        # hundreds of lines after some unrelated INSERT is not an upsert.
        if not before or m.start() - before[-1].end() > _STATEMENT_SPAN:
            continue
        table = before[-1].group(1).split(".")[-1].lower()
        if m.group(1) is None:
            yield table, None
        elif m.group(1).upper().startswith("ON"):
            yield table, "constraint"
        else:
            yield table, _cols(m.group(2))


def violations(files, uniq: dict[str, list[frozenset[str]]]):
    found = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        try:
            src = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for table, target in conflict_targets(src):
            if target == "constraint" or table not in uniq:
                continue          # named constraint / table outside this schema file
            sets = uniq[table]
            if target is None:
                ok = bool(sets)
            else:
                ok = any(s <= target for s in sets)
            if not ok:
                found.append((rel, table, "bare" if target is None else sorted(target)))
    return found


def _runtime_py_files():
    for p in ROOT.rglob("*.py"):
        parts = set(p.relative_to(ROOT).parts)
        if parts & _SKIP_DIRS:
            continue
        yield p


# ── the guard ───────────────────────────────────────────────────────────────

def test_every_on_conflict_has_a_matching_unique_index():
    uniq = unique_sets(SCHEMA.read_text(encoding="utf-8"))
    found = violations(_runtime_py_files(), uniq)
    unexpected = [v for v in found if (v[0], v[1]) not in ALLOWED]
    assert not unexpected, (
        "ON CONFLICT with no matching unique index (the clause can never fire "
        "-- see the module docstring): " + "; ".join(
            f"{p} -> {t} {tgt}" for p, t, tgt in unexpected))
    live = {(v[0], v[1]) for v in found}
    stale = [k for k in ALLOWED if k not in live]
    assert not stale, f"stale ALLOWED entries (fixed -- remove them): {stale}"


def test_the_rec_tracker_defect_is_what_this_detects():
    """Red-first: the pre-fix schema (no index) plus the pre-fix SQL is flagged."""
    schema = """
CREATE TABLE IF NOT EXISTS environmental_assets (
    asset_id     SERIAL PRIMARY KEY,
    project_co     TEXT NOT NULL,
    asset_type   TEXT NOT NULL,
    vintage_year INTEGER NOT NULL
);
"""
    uniq = unique_sets(schema)
    assert uniq["environmental_assets"] == []        # serial key is not a unique set
    src = ("INSERT INTO environmental_assets (project_co) VALUES (?) "
           "ON CONFLICT DO NOTHING")
    targets = list(conflict_targets(src))
    assert targets == [("environmental_assets", None)]


def test_a_matching_unique_index_satisfies_it():
    schema = """
CREATE TABLE IF NOT EXISTS environmental_assets (
    asset_id SERIAL PRIMARY KEY, project_co TEXT, asset_type TEXT, vintage_year INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_x ON environmental_assets(project_co, asset_type, vintage_year);
"""
    uniq = unique_sets(schema)
    assert frozenset({"project_co", "asset_type", "vintage_year"}) in uniq["environmental_assets"]
    src = ("INSERT INTO environmental_assets (a) VALUES (?) "
           "ON CONFLICT (project_co, asset_type, vintage_year) DO UPDATE SET a = 1")
    (table, target), = conflict_targets(src)
    assert any(s <= target for s in uniq[table])


def test_the_real_schema_covers_the_rec_tracker():
    uniq = unique_sets(SCHEMA.read_text(encoding="utf-8"))
    assert any(s <= frozenset({"project_co", "asset_type", "vintage_year"})
               for s in uniq["environmental_assets"])
