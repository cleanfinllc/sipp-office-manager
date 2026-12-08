"""The dashboard renews an expired CSRF token instead of failing the click.

2026-10-14: the page was loaded at 16:04Z and Approve was clicked at 19:22Z.
WTF_CSRF_TIME_LIMIT is one hour (a SOC2 control, deliberately kept) and the
page read its token once at load, so three Approve clicks returned
"CSRF validation failed — reload the page and retry".

The fix has two halves, pinned here against the REAL app and hook:
  * GET /api/auth/csrf-token mints a fresh token for the caller's session and
    is behind the auth gate;
  * the page's fetch wrapper retries once on that exact rejection
    (behaviour in tests/e2e/test_csrf_refresh_browser.py; wiring below).
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from dashboard import app as app_mod

HTML = (Path(__file__).resolve().parents[2] / "dashboard" / "templates"
        / "dashboard.html").read_text()


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(app_mod, "_AUTH_ENABLED", True)
    c = app_mod.app.test_client()
    with c.session_transaction() as s:
        s["authenticated"] = True          # Layer 4 cookie session
    return c


def _token(client):
    r = client.get("/api/auth/csrf-token")
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()["csrf_token"]


def test_an_expired_token_is_rejected_and_a_fresh_one_passes(client, monkeypatch):
    old = _token(client)
    monkeypatch.setitem(app_mod.app.config, "WTF_CSRF_TIME_LIMIT", 1)
    time.sleep(2.1)
    # A POST to a path no route owns: the CSRF hook runs first, so a 400 here
    # is the hook, and anything else means the token passed it.
    r = client.post("/api/__csrf_probe__", headers={"X-CSRFToken": old}, json={})
    assert r.status_code == 400
    assert r.get_json()["error"].startswith("CSRF validation failed")

    fresh = _token(client)
    assert fresh != old
    r = client.post("/api/__csrf_probe__", headers={"X-CSRFToken": fresh}, json={})
    assert r.status_code == 404, "a freshly minted token must pass the CSRF hook"


def test_the_token_route_is_behind_the_auth_gate(monkeypatch):
    monkeypatch.setattr(app_mod, "_AUTH_ENABLED", True)
    r = app_mod.app.test_client().get("/api/auth/csrf-token")
    assert r.status_code == 401


def test_the_route_is_get_only():
    rules = [r for r in app_mod.app.url_map.iter_rules() if r.rule == "/api/auth/csrf-token"]
    assert rules and rules[0].methods - {"HEAD", "OPTIONS"} == {"GET"}


def test_the_wrapper_refreshes_on_the_exact_server_message():
    """The client keys on the server's message prefix; if one changes, the
    retry silently stops firing."""
    src = Path(app_mod.__file__).read_text()
    assert '"CSRF validation failed' in src
    assert "const CSRF_REJECTION = 'CSRF validation failed';" in HTML
    assert "_fetch('/api/auth/csrf-token'" in HTML
