"""Part D — the Inbox Triage cache must not serve deleted rows back.

Found 2026-10-13: the operator clicked 🗑 on a triage row seven times. Every
`DELETE /api/ap/invoice/287` returned 200, the row was gone from the DB after the
first, and it stayed on screen — `/api/ap/inbox-triage` served it from a 300 s
cache that no mutating route cleared.

Two defects, both pinned here:
  * six mutating routes never called `_invalidate_triage_cache()` — the guard
    DERIVES the route list from the blueprint rather than restating it;
  * the cache was a single unkeyed entry, so Full History (?since_days=0) was
    answered from the 30-day list within the TTL.
"""
from __future__ import annotations

import ast
import inspect
import os
import sys
import textwrap
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"

# Routes that legitimately do NOT clear the triage cache, each with a reason.
# `fetch-mail` DISPATCHES a job: it writes nothing itself, the run writes the
# rows, and the client forces a rescan when the run finishes.
_ALLOWLIST = {
    "api_ap_fetch_mail": "dispatches a Cloud Run job; the run writes the rows, and the client forces a rescan when it finishes",
    "api_ap_inbox_rescan": "re-classifies one file and returns; writes nothing",
    "api_ap_inbox_suggest_vendor": "returns a suggestion; writes nothing",
    "api_ap_inbox_bulk_suggest": "returns suggestions; writes nothing",
    "api_ap_po_register_post": "writes po_register, which Inbox Triage does not render",
}


@pytest.fixture()
def app():
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "ap-triage-test-secret"
    application.register_blueprint(ap_bp)
    return application


def _user(roles):
    u = mock.Mock()
    u.is_authenticated = True
    u.is_platform_admin = "admin" in roles
    u.roles = frozenset(roles)
    u.email = "someone@example.com"
    u.has_role.side_effect = lambda *r, portfolio=None: bool(frozenset(roles).intersection(r))
    u.entitled_portfolios.return_value = None
    return u


@pytest.fixture(autouse=True)
def _auth_on():
    prev = os.environ.get("DASHBOARD_REQUIRE_AUTH")
    os.environ["DASHBOARD_REQUIRE_AUTH"] = "1"
    yield
    if prev is None:
        os.environ.pop("DASHBOARD_REQUIRE_AUTH", None)
    else:
        os.environ["DASHBOARD_REQUIRE_AUTH"] = prev


@pytest.fixture(autouse=True)
def _clear_cache():
    import dashboard.state as state
    state._triage_cache.clear()
    yield
    state._triage_cache.clear()


def _non_get_views():
    """{endpoint_name: (rule, methods)} for every non-GET route in ap_bp."""
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.register_blueprint(ap_bp)
    views = {}
    for rule in application.url_map.iter_rules():
        if not rule.endpoint.startswith("ap."):
            continue
        methods = rule.methods - {"HEAD", "OPTIONS"}
        if methods <= {"GET"}:
            continue
        views[rule.endpoint.split(".", 1)[1]] = (rule.rule, methods)
    return application, views


def test_the_derivation_found_routes():
    _, views = _non_get_views()
    assert len(views) >= 10, "a derivation that finds nothing makes the guard vacuous"
    assert "api_ap_invoice_delete" in views


def _calls_invalidate(fn) -> bool:
    """True if the function body CALLS _invalidate_triage_cache.

    An AST walk, not a substring check: a substring is satisfied by a comment
    ("TODO: call _invalidate_triage_cache()") or a docstring that merely names it.
    """
    tree = ast.parse(textwrap.dedent(inspect.getsource(inspect.unwrap(fn))))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
            if name == "_invalidate_triage_cache":
                return True
    return False


def test_every_mutating_ap_route_clears_the_triage_cache():
    application, views = _non_get_views()
    missing = []
    for name, (rule, methods) in views.items():
        if name in _ALLOWLIST:
            continue
        fn = application.view_functions[f"ap.{name}"]
        if not _calls_invalidate(fn):
            missing.append(f"{sorted(methods)} {rule} ({name})")
    assert not missing, (
        "these mutating AP routes do not clear the Inbox Triage cache, so a "
        "deleted or moved row is served back for up to 5 minutes: " + "; ".join(missing)
    )


def test_the_allowlist_names_real_routes_with_a_reason():
    _, views = _non_get_views()
    assert not (set(_ALLOWLIST) - set(views)), (
        "the allowlist names routes that no longer exist — remove them so the "
        "guard keeps meaning something"
    )
    for name, reason in _ALLOWLIST.items():
        assert reason.strip(), f"{name} is allowlisted with no reason"


# ── The cache is keyed on since_days ─────────────────────────────────────────

class _Cursor:
    def __init__(self, rows=None):
        self._rows = rows or []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Conn:
    """Supports both `with get_connection(...) as conn` and direct `.execute`."""

    def execute(self, sql, params=None):
        # The delete route first reads the row to refuse filed/paid ledger
        # records; an active, unfiled row is the deletable case.
        if "FROM invoices WHERE id = ?" in sql:
            return _Cursor([{"status": "fetched", "filed_path": None,
                             "gmail_message_id": "m1", "vendor_name": "V",
                             "invoice_number": "1"}])
        return _Cursor([])

    def rollback(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _wire_triage(app, monkeypatch, scans):
    """Mock the DB, the storage provider and the Drive reconciliation."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import _common
    import dashboard.blueprints.ap as ap
    monkeypatch.setattr(_common, "get_or_default_store", lambda s=None: object())
    monkeypatch.setattr(
        _common, "reconcile_inbox",
        lambda store, root, conn, since_days=0: (
            scans.append(since_days)
            or {"inbox_only": [], "db_only": [], "matched": 0, "since_days": since_days}
        ))
    monkeypatch.setattr(ap, "get_connection", lambda _m: _Conn())
    monkeypatch.setattr(ap, "_get_ap_inbox_root", lambda: "Invoices/Inbox")
    monkeypatch.setattr("core.auth.current_user", _user(["finance"]))


def test_full_history_is_not_answered_from_the_thirty_day_entry(app, monkeypatch):
    scans = []
    _wire_triage(app, monkeypatch, scans)
    client = app.test_client()
    client.get("/api/ap/inbox-triage?since_days=30")
    client.get("/api/ap/inbox-triage?since_days=0")
    assert scans == [30, 0], (
        "?since_days=0 must scan; a single unkeyed cache entry returned the "
        "30-day list labelled as full history"
    )
    # ...and the first window is still served from cache on a repeat.
    client.get("/api/ap/inbox-triage?since_days=30")
    assert scans == [30, 0]


def test_delete_clears_the_cache_so_the_row_cannot_come_back(app, monkeypatch):
    import dashboard.state as state
    import dashboard.blueprints.ap as ap
    # Pretend a previous triage load cached the row we are about to delete.
    state._triage_cache[0] = {"data": {"stale": True}, "expires_at": 9e18}
    monkeypatch.setattr("core.auth.current_user", _user(["finance"]))
    monkeypatch.setattr(ap, "get_connection", lambda _m: _Conn())
    monkeypatch.setattr(ap, "_ap_fetch_running_run", lambda: None)
    r = app.test_client().delete("/api/ap/invoice/287")
    assert r.status_code == 200
    assert state._triage_cache == {}, (
        "the DELETE must clear the cache or the deleted row is served back"
    )


def test_the_triage_refresh_button_forces_a_rescan():
    html = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    assert 'onclick="loadInboxTriage(undefined, true)"' in html, (
        "a user pressing ↻ Refresh is asking for fresh data; the cache is for "
        "tab switches, not for an explicit Refresh"
    )

