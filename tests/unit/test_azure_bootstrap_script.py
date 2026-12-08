"""scripts/azure-db-bootstrap.py — step sequence and failure propagation.

The bootstrap job is the ONLY thing that prepares an Azure database, so a
step it skips is a step that never happens anywhere: sipp_readonly (the
dashboard ships DB_READONLY_* credentials for it) and the final
verify_migration_state (the remote schema must match db/schema/*.sql) were
both missing until 2026-08-12.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]

spec = importlib.util.spec_from_file_location(
    "azure_db_bootstrap", ROOT / "scripts" / "azure-db-bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


def _run_main(monkeypatch, rc_by_script=None):
    """Run main() with the psycopg2 steps stubbed and subprocesses recorded."""
    rc_by_script = rc_by_script or {}
    calls = []

    monkeypatch.setattr(bootstrap, "_ensure_vector_extension", lambda: calls.append("vector"))
    monkeypatch.setattr(bootstrap, "_ensure_app_role", lambda: calls.append("app_role"))

    def fake_subprocess_run(cmd, env=None, **kwargs):
        script = cmd[1]
        calls.append((script, dict(env or {})))
        return SimpleNamespace(returncode=rc_by_script.get(Path(script).name, 0))

    monkeypatch.setattr(bootstrap.subprocess, "run", fake_subprocess_run)
    monkeypatch.setenv("DB_ADMIN_PASSWORD", "admin-pw")
    monkeypatch.setenv("DB_PASSWORD", "app-pw")
    monkeypatch.setenv("DB_DDL_USER", "sipp_admin")
    rc = bootstrap.main()
    return rc, calls


def test_full_chain_order_and_env(monkeypatch):
    rc, calls = _run_main(monkeypatch)
    assert rc == 0
    scripts = [Path(c[0]).name for c in calls if isinstance(c, tuple)]
    assert scripts == ["db_migrate.py", "grant_db_access.py",
                       "create_readonly_role.py", "verify_migration_state.py"]
    assert calls[0] == "vector" and calls[1] == "app_role"

    by_name = {Path(c[0]).name: c[1] for c in calls if isinstance(c, tuple)}
    # Migration + schema verify run as the DDL role with the ADMIN password.
    for admin_step in ("db_migrate.py", "verify_migration_state.py"):
        assert by_name[admin_step]["DB_USER"] == "sipp_admin"
        assert by_name[admin_step]["DB_PASSWORD"] == "admin-pw"
    # Grants + readonly read the split env vars themselves (app password
    # intact for the verify half of grant_db_access).
    assert by_name["grant_db_access.py"]["DB_PASSWORD"] == "app-pw"
    assert by_name["create_readonly_role.py"]["DB_PASSWORD"] == "app-pw"


def test_readonly_failure_stops_the_chain(monkeypatch):
    rc, calls = _run_main(monkeypatch, rc_by_script={"create_readonly_role.py": 3})
    assert rc == 3
    scripts = [Path(c[0]).name for c in calls if isinstance(c, tuple)]
    assert "verify_migration_state.py" not in scripts, \
        "a failed readonly step must not be followed by a green-looking verify"


def test_schema_drift_fails_the_job(monkeypatch):
    rc, _ = _run_main(monkeypatch, rc_by_script={"verify_migration_state.py": 1})
    assert rc == 1, "remote schema drift must fail the bootstrap, not report success"
