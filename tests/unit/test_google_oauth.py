"""Unit tests for the shared Google OAuth consent flow.

The critical property: a process with no TTY (dashboard subprocess, scheduler,
container) must never reach an interactive prompt. Before this guard existed,
`flow.run_local_server()` would block forever waiting for a browser callback
that could not arrive, so a dashboard-launched run hung instead of failing.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from core.google_oauth import (
    DRIVE,
    GMAIL,
    consent_hint,
    is_headless,
    is_wsl,
    run_consent_flow,
)


class _FakeStdin:
    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.fixture()
def creds_file(tmp_path: Path) -> Path:
    """A syntactically valid installed-app client secrets file."""
    p = tmp_path / "credentials.json"
    p.write_text(
        '{"installed": {"client_id": "x.apps.googleusercontent.com",'
        ' "client_secret": "s", "auth_uri": "https://accounts.google.com/o/oauth2/auth",'
        ' "token_uri": "https://oauth2.googleapis.com/token",'
        ' "redirect_uris": ["http://localhost"]}}'
    )
    return p


def test_scope_constants():
    assert GMAIL == "https://mail.google.com/"
    assert DRIVE == "https://www.googleapis.com/auth/drive"


@pytest.mark.parametrize("token_name,expected", [
    ("token-ar.json", "ar"),
    ("token-cash.json", "cash"),
    ("token-invoicing.json", "invoicing"),
    ("token-om.json", "om"),
    ("token-ap.json", "ap"),
])
def test_consent_hint_names_the_right_purpose(token_name, expected):
    hint = consent_hint(token_name)
    assert hint == f"python3 setup/refresh-gmail-token.py --purpose {expected}"


def test_cloud_run_markers_are_headless(monkeypatch):
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=True))
    monkeypatch.setenv("K_SERVICE", "sipp-ar-checker")
    assert is_headless() is True


def test_no_tty_is_headless(monkeypatch):
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN", raising=False)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=False))
    assert is_headless() is True


def test_tty_without_cloud_markers_is_interactive(monkeypatch):
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN", raising=False)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=True))
    assert is_headless() is False


def test_stdin_without_isatty_is_headless(monkeypatch):
    """Some capture layers replace stdin with an object lacking isatty()."""
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN", raising=False)
    monkeypatch.setattr(sys, "stdin", object())
    assert is_headless() is True


def test_headless_refuses_instead_of_prompting(monkeypatch, creds_file):
    """The whole point: raise a directive error, never block on input()."""
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=False))
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("prompted while headless"))

    with pytest.raises(RuntimeError) as exc:
        run_consent_flow(creds_file, [GMAIL], token_name="token-ar.json")

    msg = str(exc.value)
    assert "token-ar.json" in msg
    assert "--purpose ar" in msg


def test_missing_client_file_raises_before_any_prompt(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=True))
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("prompted"))
    with pytest.raises(FileNotFoundError):
        run_consent_flow(tmp_path / "nope.json", [GMAIL], token_name="token-ar.json")


def test_wsl_uses_manual_paste_flow(monkeypatch, creds_file):
    """On WSL2 the flow must print a URL and read the pasted redirect, not bind a port."""
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN", raising=False)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=True))
    monkeypatch.setattr("core.google_oauth.is_wsl", lambda: True)

    captured = {}

    class _FakeFlow:
        redirect_uri = None
        credentials = "FRESH_CREDS"

        def authorization_url(self, **kw):
            captured["auth_kwargs"] = kw
            return "https://accounts.google.com/o/oauth2/auth?x=1", "state"

        def fetch_token(self, authorization_response=None):
            captured["redirect"] = authorization_response

        def run_local_server(self, **kw):
            pytest.fail("run_local_server must not be used on WSL2")

    fake = _FakeFlow()
    monkeypatch.setattr(
        "google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file",
        lambda *a, **k: fake,
    )
    monkeypatch.setattr("builtins.input", lambda *a: "http://localhost/?code=abc123")

    creds = run_consent_flow(creds_file, [GMAIL, DRIVE],
                             account_hint="ops@example.com",
                             token_name="token-ap.json")

    assert creds == "FRESH_CREDS"
    assert fake.redirect_uri == "http://localhost"
    assert captured["redirect"] == "http://localhost/?code=abc123"
    # offline access is what yields a refresh token at all
    assert captured["auth_kwargs"]["access_type"] == "offline"
    assert captured["auth_kwargs"]["prompt"] == "consent"


def test_non_wsl_interactive_uses_local_server(monkeypatch, creds_file):
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN", raising=False)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=True))
    monkeypatch.setattr("core.google_oauth.is_wsl", lambda: False)

    class _FakeFlow:
        def run_local_server(self, **kw):
            assert kw["access_type"] == "offline"
            return "LOCAL_CREDS"

        def authorization_url(self, **kw):
            pytest.fail("manual flow used off-WSL")

    monkeypatch.setattr(
        "google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file",
        lambda *a, **k: _FakeFlow(),
    )
    assert run_consent_flow(creds_file, [GMAIL], token_name="token-ar.json") == "LOCAL_CREDS"


def test_is_wsl_returns_bool():
    assert isinstance(is_wsl(), bool)
