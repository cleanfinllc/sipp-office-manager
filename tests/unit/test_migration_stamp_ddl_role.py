"""Stamping is DDL, so it obeys DB_DDL_USER — and skips the DDL it doesn't need.

W1 closed the owner-role trap in three DDL paths (`db/apply_schema.py`,
`migrations/_env_shared.py`, `scripts/gcp-setup.py`) and missed the fourth: the
script W1 itself added. `verify_migration_state.py::_stamp_db` creates
`alembic_version`, which is DDL, while connecting as the app role.

It broke on this repo's own stack the first time `local-deploy.sh start` ran it.
The five databases do not share an owner — `finance_db` is owned by `postgres`
and the other four by `sipp_app` — so `public` in `finance_db` belongs to a role
`sipp_app` has no CREATE on, and the deploy aborted before any service started.

Two things were wrong, and both are pinned here:

1. The connection ignored `DB_DDL_USER`.
2. It issued `CREATE TABLE IF NOT EXISTS` unconditionally. Postgres checks
   CREATE on the schema *before* `IF NOT EXISTS` short-circuits, so the
   statement fails on a table that already exists and needed nothing done —
   which is exactly the case that ran on every single deploy.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "verify_migration_state.py"


@pytest.fixture(scope="module")
def vms():
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("_verify_migration_state", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_verify_migration_state"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _base_env(monkeypatch):
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("DB_PORT", "15433")
    monkeypatch.setenv("DB_USER", "sipp_app")
    monkeypatch.setenv("DB_PASSWORD", "apppwd")
    monkeypatch.delenv("DB_DDL_USER", raising=False)
    monkeypatch.delenv("DB_DDL_PASSWORD", raising=False)


# ── The DSN honours the DDL role ────────────────────────────────────────────

def test_without_ddl_user_the_app_role_is_used(vms):
    dsn = vms._stamp_dsn("finance_db")
    assert "user=sipp_app" in dsn


def test_ddl_user_and_password_override_the_app_role(vms, monkeypatch):
    monkeypatch.setenv("DB_DDL_USER", "postgres")
    monkeypatch.setenv("DB_DDL_PASSWORD", "ownerpwd")
    dsn = vms._stamp_dsn("finance_db")
    assert "user=postgres" in dsn
    assert "password=ownerpwd" in dsn
    assert "user=sipp_app" not in dsn


def test_ddl_user_falls_back_to_the_app_password(vms, monkeypatch):
    """DB_DDL_PASSWORD is optional — the roles often share a password locally,
    and requiring it would just reintroduce the failure under a new name."""
    monkeypatch.setenv("DB_DDL_USER", "postgres")
    dsn = vms._stamp_dsn("finance_db")
    assert "user=postgres" in dsn and "password=apppwd" in dsn


def test_the_dsn_still_selects_the_right_database(vms, monkeypatch):
    monkeypatch.setenv("DB_DDL_USER", "postgres")
    assert "finance_db" in vms._stamp_dsn("finance_db")
    assert "om_db" in vms._stamp_dsn("om_db")


# ── No DDL is issued when none is needed ────────────────────────────────────

class _Cur:
    def __init__(self, exists):
        self.exists, self.sql = exists, []

    def execute(self, sql, params=None):
        self.sql.append(" ".join(sql.split()))
        if "to_regclass" in sql:
            self._row = (self.exists,)
        elif "COUNT(*)" in sql:
            self._row = (1,)
        else:
            self._row = None

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, exists):
        self.cur = _Cur(exists)
        self.committed = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True

    def close(self):
        pass


def test_an_existing_table_is_never_re_created(vms, monkeypatch):
    """THE regression: `CREATE TABLE IF NOT EXISTS` on an existing table still
    needs CREATE on the schema, so it failed on every deploy while doing
    nothing. The table's existence is checked first."""
    conn = _Conn(exists=True)
    monkeypatch.setattr(vms.psycopg2, "connect", lambda dsn: conn)
    vms._stamp_db("finance_db", "0005_slb_covenants_reconcile")
    assert not any("CREATE TABLE" in s for s in conn.cur.sql), conn.cur.sql
    assert conn.committed


def test_a_missing_table_is_created(vms, monkeypatch):
    conn = _Conn(exists=False)
    monkeypatch.setattr(vms.psycopg2, "connect", lambda dsn: conn)
    vms._stamp_db("ap_db", "0003_rename_project_co")
    assert any("CREATE TABLE alembic_version" in s for s in conn.cur.sql)


def test_a_denied_create_names_the_role_and_the_fix(vms, monkeypatch):
    """A raw psycopg2 traceback out of a deploy script says nothing about which
    of five databases, which role, or what to set."""
    class _Denied(_Conn):
        def cursor(self):
            cur = _Cur(exists=False)
            real = cur.execute

            def boom(sql, params=None):
                real(sql, params)
                if "CREATE TABLE" in sql:
                    raise vms.psycopg2.Error("permission denied for schema public")
            cur.execute = boom
            return cur

    conn = _Denied(exists=False)
    conn.info = type("I", (), {"user": "sipp_app"})()
    monkeypatch.setattr(vms.psycopg2, "connect", lambda dsn: conn)

    with pytest.raises(SystemExit) as exc:
        vms._stamp_db("finance_db", "0005")
    msg = str(exc.value)
    assert "finance_db" in msg
    assert "sipp_app" in msg
    assert "DB_DDL_USER" in msg


# ── Every DDL path reads the same escape hatch ──────────────────────────────

def test_all_four_ddl_paths_honour_db_ddl_user():
    """Three did; the fourth is what broke. Adding a fifth without it repeats
    this exactly."""
    for rel in ("db/apply_schema.py",
                "migrations/_env_shared.py",
                "scripts/gcp-setup.py",
                "scripts/verify_migration_state.py"):
        assert "DB_DDL_USER" in (ROOT / rel).read_text(), rel
