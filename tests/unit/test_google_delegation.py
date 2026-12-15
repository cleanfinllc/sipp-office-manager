"""Unit tests for service-account Gmail auth (domain-wide delegation).

Two properties matter most:
  1. Delegation is strictly opt-in — absent config, every agent keeps using
     OAuth tokens exactly as before.
  2. When enabled, no token file is touched at all, so nothing can expire.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core import google_delegation as gd


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("GMAIL_AUTH", "GMAIL_DELEGATED_USER", "GMAIL_SA_KEY_FILE",
                "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def sa_key(tmp_path: Path) -> Path:
    p = tmp_path / "sa.json"
    p.write_text(json.dumps({
        "type": "service_account",
        "client_email": "runner@proj.iam.gserviceaccount.com",
        "client_id": "123456789",
        "project_id": "proj",
    }))
    return p


def _tenant(monkeypatch, **values):
    """Point the module's tenant lookup at an inline dict."""
    monkeypatch.setattr(gd, "_tenant", lambda: values)


# ── mode selection ──────────────────────────────────────────────────────────

def test_defaults_to_oauth_when_unconfigured(monkeypatch):
    _tenant(monkeypatch)
    assert gd.gmail_auth_mode() == gd.MODE_OAUTH
    assert gd.is_delegation_enabled() is False


def test_config_enables_service_account(monkeypatch):
    _tenant(monkeypatch, gmail_auth="service_account")
    assert gd.is_delegation_enabled() is True


@pytest.mark.parametrize("alias", ["service_account", "sa", "delegated", "SERVICE_ACCOUNT", " sa "])
def test_mode_aliases(monkeypatch, alias):
    _tenant(monkeypatch, gmail_auth=alias)
    assert gd.is_delegation_enabled() is True


@pytest.mark.parametrize("value", ["oauth", "", "nonsense", None])
def test_unrecognized_mode_falls_back_to_oauth(monkeypatch, value):
    _tenant(monkeypatch, gmail_auth=value)
    assert gd.gmail_auth_mode() == gd.MODE_OAUTH


def test_env_overrides_config(monkeypatch):
    _tenant(monkeypatch, gmail_auth="oauth")
    monkeypatch.setenv("GMAIL_AUTH", "service_account")
    assert gd.is_delegation_enabled() is True


# ── drive mode ──────────────────────────────────────────────────────────────

def test_drive_follows_gmail_by_default(monkeypatch):
    """One admin authorization covers both scopes, so Drive tracks Gmail."""
    _tenant(monkeypatch, gmail_auth="service_account")
    assert gd.is_drive_delegation_enabled() is True

    _tenant(monkeypatch, gmail_auth="oauth")
    assert gd.is_drive_delegation_enabled() is False


def test_drive_can_be_pinned_independently(monkeypatch):
    _tenant(monkeypatch, gmail_auth="service_account", drive_auth="oauth")
    assert gd.is_delegation_enabled() is True
    assert gd.is_drive_delegation_enabled() is False

    _tenant(monkeypatch, gmail_auth="oauth", drive_auth="service_account")
    assert gd.is_delegation_enabled() is False
    assert gd.is_drive_delegation_enabled() is True


def test_drive_env_overrides_config(monkeypatch):
    _tenant(monkeypatch, gmail_auth="service_account")
    monkeypatch.setenv("DRIVE_AUTH", "oauth")
    assert gd.is_drive_delegation_enabled() is False


# ── purpose / subject resolution ────────────────────────────────────────────

@pytest.mark.parametrize("token_name,purpose", [
    ("token-om.json", "om"),
    ("token-invoicing.json", "invoicing"),
    ("ar", "ar"),
])
def test_purpose_from_token_name(token_name, purpose):
    assert gd.purpose_from_token_name(token_name) == purpose


def test_per_purpose_subject_wins(monkeypatch):
    _tenant(monkeypatch,
            gmail_delegated_user="default@example.com",
            gmail_delegated_users={"ar": "billing@example.com"})
    assert gd.delegated_subject("ar") == "billing@example.com"
    assert gd.delegated_subject("om") == "default@example.com"


def test_env_subject_beats_tenant_default(monkeypatch):
    _tenant(monkeypatch, gmail_delegated_user="default@example.com")
    monkeypatch.setenv("GMAIL_DELEGATED_USER", "override@example.com")
    assert gd.delegated_subject("om") == "override@example.com"


def test_per_purpose_beats_env(monkeypatch):
    _tenant(monkeypatch, gmail_delegated_users={"ap": "ap@example.com"})
    monkeypatch.setenv("GMAIL_DELEGATED_USER", "override@example.com")
    assert gd.delegated_subject("ap") == "ap@example.com"


def test_subject_falls_back_to_company_profile(monkeypatch):
    _tenant(monkeypatch)
    monkeypatch.setattr(
        "core.config_loader.get_config",
        lambda name=None, **k: {"gmail": {"from_email": "ops@example.com"}},
    )
    assert gd.delegated_subject("cash") == "ops@example.com"


# ── key resolution ──────────────────────────────────────────────────────────

def test_sa_key_prefers_gmail_specific_env(monkeypatch, sa_key, tmp_path):
    other = tmp_path / "other.json"
    other.write_text("{}")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(other))
    monkeypatch.setenv("GMAIL_SA_KEY_FILE", str(sa_key))
    assert gd.sa_key_path() == sa_key


def test_sa_key_missing_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(gd, "DEFAULT_SA_KEY", tmp_path / "absent.json")
    assert gd.sa_key_path() is None


# ── credential construction ─────────────────────────────────────────────────

def test_delegated_credentials_impersonates_subject(monkeypatch, sa_key):
    _tenant(monkeypatch, gmail_delegated_user="ops@example.com")
    monkeypatch.setenv("GMAIL_SA_KEY_FILE", str(sa_key))

    seen = {}

    class _Creds:
        def with_subject(self, subject):
            seen["subject"] = subject
            return f"DELEGATED:{subject}"

    def _from_file(path, scopes=None):
        seen["path"] = path
        seen["scopes"] = scopes
        return _Creds()

    monkeypatch.setattr(
        "google.oauth2.service_account.Credentials.from_service_account_file",
        staticmethod(_from_file),
    )

    out = gd.delegated_credentials(["https://mail.google.com/"], "om")
    assert out == "DELEGATED:ops@example.com"
    assert seen["subject"] == "ops@example.com"
    assert seen["scopes"] == ["https://mail.google.com/"]
    assert seen["path"] == str(sa_key)


def test_missing_key_raises_actionable_error(monkeypatch, tmp_path):
    _tenant(monkeypatch, gmail_delegated_user="ops@example.com")
    monkeypatch.setattr(gd, "DEFAULT_SA_KEY", tmp_path / "absent.json")
    with pytest.raises(RuntimeError, match="GMAIL_SA_KEY_FILE"):
        gd.delegated_credentials(["s"], "om")


def test_missing_subject_raises_actionable_error(monkeypatch, sa_key):
    _tenant(monkeypatch)
    monkeypatch.setenv("GMAIL_SA_KEY_FILE", str(sa_key))
    monkeypatch.setattr("core.config_loader.get_config", lambda name=None, **k: {})
    with pytest.raises(RuntimeError, match="gmail_delegated_user"):
        gd.delegated_credentials(["s"], "ar")


# ── error hints ─────────────────────────────────────────────────────────────

def test_unauthorized_client_hint_names_client_id(monkeypatch, sa_key):
    _tenant(monkeypatch, gmail_delegated_user="ops@example.com")
    monkeypatch.setenv("GMAIL_SA_KEY_FILE", str(sa_key))
    hint = gd.delegation_error_hint("ar", Exception("unauthorized_client: Client is unauthorized"))
    assert "123456789" in hint
    assert "Domain-wide delegation" in hint


def test_invalid_grant_hint_names_mailbox(monkeypatch, sa_key):
    _tenant(monkeypatch, gmail_delegated_user="ops@example.com")
    monkeypatch.setenv("GMAIL_SA_KEY_FILE", str(sa_key))
    hint = gd.delegation_error_hint("ar", Exception("invalid_grant: bad subject"))
    assert "ops@example.com" in hint


# ── provider precedence ─────────────────────────────────────────────────────

def test_provider_uses_delegation_and_ignores_token_file(monkeypatch, tmp_path):
    """With delegation on, no token file is read — that is the whole point."""
    # The legacy core.providers.email.gmail module was removed (backlog W3.6);
    # the delegation path now lives on GmailProvider._get_service.
    from core.providers.mail.gmail_provider import GmailProvider

    monkeypatch.setattr("core.google_delegation.is_delegation_enabled", lambda: True)
    called = {}

    def _fake_build(scopes, purpose):
        called["scopes"] = scopes
        called["purpose"] = purpose
        return "GMAIL_SVC"

    monkeypatch.setattr("core.google_delegation.build_gmail_service", _fake_build)

    missing_token = tmp_path / "token-ar.json"   # deliberately does not exist
    svc = GmailProvider(
        credentials_path=str(missing_token),
        credentials_file=str(tmp_path / "credentials.json"),
    )._get_service()

    assert svc == "GMAIL_SVC"
    assert called["purpose"] == "ar"
    assert not missing_token.exists()


@pytest.mark.parametrize("recorded,expected", [
    # A token granted Gmail+Drive must be loaded with both, or refreshing it
    # rewrites the file with only Gmail and every scope check starts failing.
    (["https://mail.google.com/", "https://www.googleapis.com/auth/drive"],
     ["https://mail.google.com/", "https://www.googleapis.com/auth/drive"]),
    (["https://mail.google.com/"], ["https://mail.google.com/"]),
    # Never inflate a claim beyond what the provider actually needs.
    (["https://www.googleapis.com/auth/drive"], ["https://mail.google.com/"]),
    ([], ["https://mail.google.com/"]),
])
def test_refresh_preserves_recorded_scopes(tmp_path, recorded, expected):
    from core.providers.mail.gmail_compat import _token_scopes

    token = tmp_path / "token-om.json"
    token.write_text(json.dumps({"scopes": recorded, "refresh_token": "r"}))
    assert _token_scopes(token) == expected


def test_token_scopes_survives_unreadable_file(tmp_path):
    from core.providers.mail.gmail_compat import _token_scopes

    token = tmp_path / "token-om.json"
    token.write_text("{not json")
    assert _token_scopes(token) == ["https://mail.google.com/"]


def test_provider_keeps_oauth_path_when_delegation_disabled(monkeypatch, tmp_path):
    """Delegation off -> OAuth state machine. Missing token + headless -> raises."""
    from core.providers.mail.gmail_provider import GmailProvider

    monkeypatch.setattr("core.google_delegation.is_delegation_enabled", lambda: False)
    monkeypatch.setattr(
        "core.google_delegation.build_gmail_service",
        lambda *a, **k: pytest.fail("delegation used while disabled"),
    )
    monkeypatch.setattr("core.google_oauth.is_headless", lambda: True)
    (tmp_path / "credentials.json").write_text("{}")

    with pytest.raises(RuntimeError):
        GmailProvider(
            credentials_path=str(tmp_path / "token-ar.json"),
            credentials_file=str(tmp_path / "credentials.json"),
        )._get_service()


# ── operator tooling ────────────────────────────────────────────────────────

def test_check_all_is_delegation_aware(monkeypatch, tmp_path):
    """Under delegation, no agent reads a token file.

    Reporting them as "missing — needs re-consent" sent the operator off to mint
    six credentials that nothing would ever load. The check must defer to the
    delegation probe instead.
    """
    import subprocess
    import sys as _sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "setup" / "refresh-gmail-token.py"
    env = {**__import__("os").environ, "GMAIL_AUTH": "service_account"}
    proc = subprocess.run([_sys.executable, str(script), "--check-all"],
                          capture_output=True, text=True, timeout=120, env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "domain-wide delegation" in proc.stdout
    assert "check-gmail-delegation.py" in proc.stdout
    # The misleading advice must be gone
    assert "Needs re-consent" not in proc.stdout
