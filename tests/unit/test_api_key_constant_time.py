"""S2 + S3 — constant-time API-key compare and the cloud auth-off guard.

S2 (kimi-k3 B4): the X-API-Key header check and the /api/auth/login form
check used plain `==`, which is timing-attackable against a shared secret.
Both must use hmac.compare_digest, and a static guard pins that no
`== DASHBOARD_API_KEY` ever returns.

S3 (kimi-k3 B5): the K_SERVICE/CLOUD_PLATFORM startup guards lived INSIDE
`if _AUTH_ENABLED:`, so an auth-off deploy skipped them. The new guard is
unconditional and raises at module load when auth is disabled in a cloud
runtime.
"""
from __future__ import annotations

import re

import pytest

from dashboard import app as app_mod


@pytest.fixture()
def _auth_off_env(monkeypatch):
    """The S3 helper reads env directly, so tests must not depend on import-time state."""
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_PLATFORM", raising=False)


# ── S2: constant-time comparison ────────────────────────────────────────────

class TestApiKeyConstantTime:
    @pytest.fixture()
    def api_key(self, monkeypatch):
        # _AUTH_ENABLED is frozen when dashboard.app is first imported, so it
        # depends on whichever test imported it first: with auth off,
        # _enforce_auth() returns None before comparing any key, and the
        # header tests failed in a whole-suite run (2026-11-30) while passing
        # alone. Set both for the test and restore both afterwards — the login
        # tests used to set _AUTH_ENABLED = True and leave it set.
        monkeypatch.setattr(app_mod, "DASHBOARD_API_KEY", "correct-key")
        monkeypatch.setattr(app_mod, "_AUTH_ENABLED", True)
        yield "correct-key"

    def test_correct_key_accepts_header(self, api_key):
        with app_mod.app.test_request_context("/api/x", headers={"X-API-Key": api_key}):
            assert app_mod._enforce_auth() is None
            from flask import session as flask_session
            assert flask_session.get("api_key_auth") is True

    def test_wrong_key_rejected_by_header(self, api_key):
        with app_mod.app.test_request_context("/api/x", headers={"X-API-Key": "wrong"}):
            resp = app_mod._enforce_auth()
            assert isinstance(resp, tuple) and resp[1] == 401

    def test_correct_key_accepts_login_form(self, api_key):
        client = app_mod.app.test_client()
        resp = client.post("/api/auth/login", json={"api_key": api_key})
        assert resp.status_code == 200

    def test_wrong_key_rejected_by_login_form(self, api_key):
        client = app_mod.app.test_client()
        resp = client.post("/api/auth/login", json={"api_key": "wrong"})
        assert resp.status_code == 401

    def test_empty_configured_key_never_accepts(self, monkeypatch):
        monkeypatch.setattr(app_mod, "DASHBOARD_API_KEY", "")
        monkeypatch.setattr(app_mod, "_AUTH_ENABLED", True)
        with app_mod.app.test_request_context("/api/x", headers={"X-API-Key": ""}):
            resp = app_mod._enforce_auth()
            assert isinstance(resp, tuple) and resp[1] == 401

    def test_no_plain_equality_on_api_key(self):
        """Static guard: the `==` comparison must never return."""
        src = app_mod.__file__
        with open(src, encoding="utf-8") as f:
            code = f.read()
        offenders = re.findall(r"[^=!]==\s*DASHBOARD_API_KEY", code)
        assert not offenders, f"plain == on DASHBOARD_API_KEY found in {src}: {offenders}"
        assert "hmac.compare_digest" in code


# ── S3: cloud auth-off guard ─────────────────────────────────────────────────

class TestCloudAuthGuard:
    def test_auth_off_in_cloud_raises(self, _auth_off_env, monkeypatch):
        monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "0")
        monkeypatch.setenv("K_SERVICE", "sipp-dashboard")
        assert app_mod._cloud_auth_disabled_in_cloud() is True
        with pytest.raises(RuntimeError):
            app_mod._enforce_cloud_auth_guard()

    def test_auth_off_in_cloud_platform_raises(self, _auth_off_env, monkeypatch):
        monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "0")
        monkeypatch.setenv("CLOUD_PLATFORM", "projects/12345")
        with pytest.raises(RuntimeError):
            app_mod._enforce_cloud_auth_guard()

    def test_auth_enabled_in_cloud_ok(self, _auth_off_env, monkeypatch):
        monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")
        monkeypatch.setenv("K_SERVICE", "sipp-dashboard")
        assert app_mod._cloud_auth_disabled_in_cloud() is False
        app_mod._enforce_cloud_auth_guard()  # must not raise

    def test_auth_off_outside_cloud_ok(self, _auth_off_env, monkeypatch):
        monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "0")
        assert app_mod._cloud_auth_disabled_in_cloud() is False
        app_mod._enforce_cloud_auth_guard()  # local dev is allowed to be auth-off
