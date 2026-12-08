"""No host-side tool reaches a database by defaulting to 127.0.0.1:5432.

From 2026-11-09 to 12-08 Cloud SQL logged failed sipp_app logins only on days
with hands-on sessions. Every scheduled client held the right password; the
failures came from host-side tools with no DB_PORT, which defaulted to 5432,
where a production Cloud SQL proxy (started by the daily backup on 12-01) was
still listening a week later. They carried the test password and were refused.
With the right one they would have written to production.

Two rules, pinned here: a TCP DB_HOST must name its port, and the production
proxy is not on 5432.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

import db.connection as dbc

ROOT = Path(__file__).resolve().parents[2]
ADMIN_SCRIPTS = ["db-backup.py", "db-restore.py", "grant_db_access.py",
                 "create_readonly_role.py", "drop-misplaced-tables.py"]


def test_a_tcp_host_without_db_port_is_refused(monkeypatch):
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.delenv("DB_PORT", raising=False)
    with pytest.raises(RuntimeError, match="DB_PORT is not set"):
        dbc._get_postgres_dsn("om")


def test_a_named_port_is_used(monkeypatch):
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("DB_PORT", "15433")
    assert " port=15433 " in dbc._get_postgres_dsn("om")


def test_a_unix_socket_host_keeps_working_without_a_port(monkeypatch):
    """Cloud Run's /cloudsql/<instance> socket: the port is not a route."""
    monkeypatch.setenv("DB_HOST", "/cloudsql/p:r:i")
    monkeypatch.delenv("DB_PORT", raising=False)
    assert " port=5432 " in dbc._get_postgres_dsn("om")


def test_the_production_proxy_port_is_not_postgres_default(monkeypatch):
    monkeypatch.delenv("SIPP_PROXY_PORT", raising=False)
    assert dbc.cloud_sql_proxy_port() != 5432
    monkeypatch.setenv("SIPP_PROXY_PORT", "15999")
    assert dbc.cloud_sql_proxy_port() == 15999


def test_the_proxy_listens_on_its_own_port_not_the_callers_db_port():
    """An inherited DB_PORT=15433 used to start the proxy on the DR port."""
    env = {"PATH": "/usr/bin:/bin", "DB_PORT": "15433", "HOME": str(Path.home())}
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "cloud-sql-proxy.py"), "port"],
                         capture_output=True, text=True, env=env, cwd=ROOT, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == str(dbc.CLOUD_SQL_PROXY_PORT_DEFAULT)


@pytest.mark.parametrize("name", ADMIN_SCRIPTS)
def test_admin_scripts_carry_no_5432_default(name):
    src = (ROOT / "scripts" / name).read_text()
    assert not re.search(r"""DB_PORT["']\s*,\s*["']5432""", src), name
    assert "require_db_port" in src, name


@pytest.mark.parametrize("name", [n for n in ADMIN_SCRIPTS if n != "db-restore.py"])
def test_admin_scripts_refuse_to_run_without_db_port(name):
    env = {"PATH": "/usr/bin:/bin", "DB_HOST": "127.0.0.1", "HOME": str(Path.home())}
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / name)],
                         capture_output=True, text=True, env=env, cwd=ROOT, timeout=60)
    assert out.returncode != 0
    assert "DB_PORT is not set" in out.stderr + out.stdout


def test_callers_that_mean_production_ask_the_proxy_for_its_port():
    deploy = (ROOT / "deploy.py").read_text()
    assert 'DB_PORT="5432"' not in deploy
    assert deploy.count("DB_PORT=_proxy_port()") == 3   # grants, verify, migrate
    backup = (ROOT / "scripts" / "cloud-backup.sh").read_text()
    assert "DB_PORT=5432" not in backup
    assert 'PROXY_PORT="$(python3 scripts/cloud-sql-proxy.py port)"' in backup


def test_the_backup_stops_a_proxy_it_started():
    backup = (ROOT / "scripts" / "cloud-backup.sh").read_text()
    assert re.search(r"trap '.*cloud-sql-proxy\.py stop.*' EXIT", backup)
    assert 'if [ "$PROXY_WAS_UP" = 0 ]' in backup
