"""Guards for four defects found while redeploying on 2026-09-01.

Each one reported success while being wrong, which is why each is pinned here
rather than left to a reviewer's eye:

1. `local-deploy.sh` only checked image staleness for services that were
   already RUNNING, so `start` — whose entire job is starting stopped services
   — launched images 76 commits behind HEAD and announced nothing stale.
2. `verify_migration_state.py` printed `stamped` and `head` but never compared
   them, so a database carrying 0016's schema while stamped 0014 reported
   "OK (no drift)".
3. `db/schema_postgres.sql` lacked `dashboard_usage` and three `runs` columns
   that alembic 0015/0016 create, so a database built from the schema files
   alone silently lacked them. The existing parity guard only checks
   migrations ⊆ schema file; this is the reverse direction.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LOCAL_DEPLOY = ROOT / "scripts" / "local-deploy.sh"
VERIFY = ROOT / "scripts" / "verify_migration_state.py"
SCHEMA = ROOT / "db" / "schema_postgres.sql"
SPLIT_OM = ROOT / "db" / "schema" / "schema_office_manager_db.sql"
MIGRATIONS = ROOT / "migrations" / "office_manager_db" / "versions"


# ── 1. staleness check must cover stopped services ───────────────────────────

def _ensure_fresh_images_body() -> str:
    src = LOCAL_DEPLOY.read_text()
    start = src.index("ensure_fresh_images()")
    return src[start:src.index("\n}", start)]


def test_staleness_check_does_not_skip_stopped_services():
    body = _ensure_fresh_images_body()
    assert "--status running" not in body, (
        "ensure_fresh_images filters on `--status running`, so a STOPPED "
        "service is never checked — which is exactly what `start` is about to "
        "launch. This let start run images 76 commits behind HEAD.")
    assert "docker compose config --services" in body, (
        "iterate services defined in compose, not only running ones")


def test_build_info_readable_from_a_stopped_service():
    src = LOCAL_DEPLOY.read_text()
    assert "_build_info()" in src, "expected a _build_info helper"
    body = src[src.index("_build_info()"):src.index("image_is_stale()")]
    assert "run --rm --no-deps" in body, (
        "`docker compose exec` requires a running container; a stopped "
        "service needs `run --rm --no-deps` to read /app/build-info.json")


# ── 2. stamp drift must not read as OK ───────────────────────────────────────

def test_verify_compares_stamp_against_head():
    src = VERIFY.read_text()
    assert "stamp_behind" in src, (
        "verify_migration_state prints `stamped` and `head` but must also "
        "COMPARE them; without it a stamp two revisions behind reported "
        "'OK (no drift)'")
    assert re.search(r"stamp_behind\s*=\s*bool\(head\)\s*and\s*stamped\s*!=\s*head", src), (
        "stamp_behind must be `head is set and stamped != head`")


def test_stamp_drift_is_not_reported_as_clean():
    src = VERIFY.read_text()
    # The unconditional "OK (no drift)" must now be gated on stamp state.
    assert 'if clean and stamp_behind:' in src, (
        "a schema-clean but stamp-behind database must not print 'OK (no drift)'")
    assert "SCHEMA CLEAN, BUT STAMP BEHIND HEAD" in src, (
        "the final verdict must distinguish stamp drift from schema drift")


def test_stamp_drift_does_not_block_the_stamp_correction():
    """--stamp is gated on SCHEMA cleanliness only.

    Folding stamp drift into `all_clean` would make --stamp refuse to perform
    the very correction it exists for — and local-deploy.sh calls it with
    --stamp on every start.
    """
    src = VERIFY.read_text()
    refusal = src.index("--stamp refused")
    guard = src.rindex("if not all_clean:", 0, refusal)
    assert "stamp_behind" not in src[guard:refusal], (
        "--stamp must be gated on schema drift only, never on stamp drift")


def test_successful_stamp_clears_the_finding():
    src = VERIFY.read_text()
    post = src[src.index("POST-STAMP VERIFY"):]
    assert "stamp_drift.remove" in post, (
        "after stamping, the pre-stamp finding must be recomputed from what "
        "the database now reports — otherwise --stamp fixes the state and "
        "still exits non-zero")


# ── 3. canonical schema must not lag the migration chain ─────────────────────

def _migration_created_objects() -> tuple[set[str], set[str]]:
    """(tables, runs-columns) that the office_manager chain creates."""
    tables, runs_cols = set(), set()
    for path in MIGRATIONS.glob("*.py"):
        text = path.read_text()
        # Require the opening paren / a type after the name: migration
        # DOCSTRINGS contain prose like "CREATE TABLE IF NOT EXISTS so it is
        # safe on existing databases", which a bare \w+ happily matched as a
        # table called "so".
        tables |= set(re.findall(
            r"CREATE TABLE IF NOT EXISTS (\w+)\s*\(", text))
        runs_cols |= set(re.findall(
            r"ALTER TABLE runs ADD COLUMN IF NOT EXISTS (\w+)\s+\w", text))
    return tables, runs_cols


@pytest.mark.parametrize("schema_file", [SCHEMA, SPLIT_OM], ids=lambda p: p.name)
def test_migration_created_tables_exist_in_canonical_schema(schema_file):
    """The reverse of test_finance_schema_parity: schema file ⊇ migrations.

    `dashboard_usage` existed in 0016 and on every deployed database but not in
    the schema files, so `init-db.sh` (which never runs alembic) built a
    database without it.
    """
    tables, _ = _migration_created_objects()
    text = schema_file.read_text()
    missing = sorted(t for t in tables
                     if f"CREATE TABLE IF NOT EXISTS {t}" not in text)
    assert not missing, (
        f"{schema_file.name} is missing tables the migration chain creates: "
        f"{', '.join(missing)}. A database built from the schema files alone "
        f"would lack them.")


@pytest.mark.parametrize("schema_file", [SCHEMA, SPLIT_OM], ids=lambda p: p.name)
def test_migration_added_runs_columns_exist_in_canonical_schema(schema_file):
    _, runs_cols = _migration_created_objects()
    runs_block = re.search(r"CREATE TABLE IF NOT EXISTS runs \((.*?)\n\);",
                           schema_file.read_text(), re.S)
    assert runs_block, f"runs table not found in {schema_file.name}"
    body = runs_block.group(1)
    missing = sorted(c for c in runs_cols if not re.search(rf"\b{c}\b", body))
    assert not missing, (
        f"{schema_file.name}'s runs table is missing columns the migration "
        f"chain adds: {', '.join(missing)}")


# ── a drop-only revision must not be refused as drift ───────────────────────

def _preflight_with_verify_rc(monkeypatch, rc: int) -> bool:
    import importlib.util
    import subprocess
    import types
    spec = importlib.util.spec_from_file_location(
        "db_migrate_under_test", ROOT / "scripts" / "db_migrate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_is_empty", lambda db: False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=rc, stdout="", stderr=""))
    return mod._preflight_upgrade(["om_db"])


def test_stamp_behind_with_nothing_to_create_is_safe_to_upgrade(monkeypatch):
    """verify exit 4: schema clean, stamp recorded, pending revisions create
    nothing (a DROP). It was reported as drift, so the revision that drops a
    table would never have been applied by a deploy."""
    assert _preflight_with_verify_rc(monkeypatch, 4) is True


def test_unstamped_database_with_tables_still_blocks(monkeypatch):
    assert _preflight_with_verify_rc(monkeypatch, 1) is False


def test_verify_separates_a_recorded_stamp_from_no_stamp():
    src = (ROOT / "scripts" / "verify_migration_state.py").read_text()
    assert "return 1 if unstamped else 4" in src
