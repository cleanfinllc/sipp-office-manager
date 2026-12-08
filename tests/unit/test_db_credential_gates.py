"""Credential plumbing for the DB scripts across GCP/Azure/local.

Three gates, one theme: a password resolver that guesses wrong does not look
wrong — it looks like a clean auth failure three subprocesses later.

- migrations/_env_shared connects as DB_DDL_USER but read DB_PASSWORD, which
  on Azure is the APP password (W10 live finding 2: every dashboard
  cold-start migrate failed auth as sipp_admin).
- grant_db_access/create_readonly_role shelled to gcloud whenever an env var
  was missing — on Azure that dies inside a confusing gcloud invocation, and
  gating on $PROJECT_ID alone broke the local-GCP workflow where the project
  id comes only from config/tenant.json.
- create_readonly_role hardcoded sslmode=disable, unusable against a
  Flexible Server FQDN that requires TLS.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── _env_shared: the DDL role gets the DDL password ──────────────────────────

def test_env_shared_prefers_ddl_password_for_the_ddl_user(monkeypatch):
    from migrations import _env_shared
    monkeypatch.setenv("DB_DDL_USER", "sipp_admin")
    monkeypatch.setenv("DB_DDL_PASSWORD", "ddl-pw")
    monkeypatch.setenv("DB_PASSWORD", "app-pw")
    assert _env_shared._get_password() == "ddl-pw"


def test_env_shared_falls_back_to_db_password(monkeypatch):
    from migrations import _env_shared
    monkeypatch.delenv("DB_DDL_USER", raising=False)
    monkeypatch.setenv("DB_DDL_PASSWORD", "ddl-pw")  # ignored without the user
    monkeypatch.setenv("DB_PASSWORD", "app-pw")
    assert _env_shared._get_password() == "app-pw"

    monkeypatch.setenv("DB_DDL_USER", "sipp_admin")
    monkeypatch.delenv("DB_DDL_PASSWORD", raising=False)
    assert _env_shared._get_password() == "app-pw"


# ── grant_db_access: gcloud fallback gate ────────────────────────────────────

def _grant_mod():
    return _load("grant_db_access_mod", ROOT / "scripts" / "grant_db_access.py")


def test_gcloud_gate_blocks_non_gcp_platforms(monkeypatch):
    mod = _grant_mod()
    monkeypatch.setattr(mod, "PROJECT_ID", "real-project")
    monkeypatch.setenv("CLOUD_PLATFORM", "azure")
    assert mod._gcloud_fallback_available() is False


def test_gcloud_gate_blocks_placeholder_projects(monkeypatch):
    mod = _grant_mod()
    monkeypatch.delenv("CLOUD_PLATFORM", raising=False)
    for placeholder in ("", "CHANGE_ME", "your-gcp-project-id"):
        monkeypatch.setattr(mod, "PROJECT_ID", placeholder)
        assert mod._gcloud_fallback_available() is False, placeholder


def test_gcloud_gate_allows_tenant_json_project(monkeypatch):
    # The project id resolved from config/tenant.json (no $PROJECT_ID env) is
    # a legitimate local-GCP workflow — the old env-only gate broke it.
    mod = _grant_mod()
    monkeypatch.delenv("CLOUD_PLATFORM", raising=False)
    monkeypatch.delenv("PROJECT_ID", raising=False)
    monkeypatch.setattr(mod, "PROJECT_ID", "tenant-json-project")
    assert mod._gcloud_fallback_available() is True


# ── create_readonly_role: sslmode + gate ─────────────────────────────────────

def _readonly_mod():
    return _load("create_readonly_role_mod", ROOT / "scripts" / "create_readonly_role.py")


def test_readonly_connect_requires_ssl_for_fqdn(monkeypatch):
    mod = _readonly_mod()
    captured = {}
    monkeypatch.setattr(mod.psycopg2, "connect", lambda **kw: captured.update(kw))
    monkeypatch.delenv("DB_SSLMODE", raising=False)

    monkeypatch.setattr(mod, "DB_HOST", "sipp-db.postgres.database.azure.com")
    mod._connect("u", "p", "om_db")
    assert captured["sslmode"] == "require"

    monkeypatch.setattr(mod, "DB_HOST", "127.0.0.1")
    mod._connect("u", "p", "om_db")
    assert captured["sslmode"] == "disable"

    monkeypatch.setenv("DB_SSLMODE", "verify-full")
    mod._connect("u", "p", "om_db")
    assert captured["sslmode"] == "verify-full"


def test_readonly_secret_never_shells_to_gcloud_on_azure(monkeypatch):
    import pytest
    mod = _readonly_mod()
    monkeypatch.setenv("CLOUD_PLATFORM", "azure")
    monkeypatch.setattr(mod, "PROJECT_ID", "real-project")
    monkeypatch.delenv("DB_ADMIN_PASSWORD", raising=False)

    def boom(*a, **kw):
        raise AssertionError("gcloud must not run on a non-GCP platform")

    monkeypatch.setattr(mod.subprocess, "run", boom)
    with pytest.raises(SystemExit):
        mod._secret("db-postgres-password", "DB_ADMIN_PASSWORD")


def test_readonly_secret_env_var_wins(monkeypatch):
    mod = _readonly_mod()
    monkeypatch.setenv("DB_ADMIN_PASSWORD", "from-env\n")
    assert mod._secret("db-postgres-password", "DB_ADMIN_PASSWORD") == "from-env"
