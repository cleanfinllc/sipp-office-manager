"""`POST /api/chat/actions/<id>/decide` — the chat card's Approve / Reject.

Who may decide, what reaches ``service.decide``, and the status code an
operator sees for each outcome. The executor's own claim/re-check is pinned in
``test_orchestrator_service.py``; here the service is faked.
"""
from __future__ import annotations

from unittest import mock

import pytest
from flask import Flask


@pytest.fixture()
def app():
    from dashboard.blueprints.ops import ops_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "orchestrator-route-test"
    application.register_blueprint(ops_bp)
    return application


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch):
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")


def _user(roles):
    u = mock.Mock()
    u.is_authenticated = True
    u.is_platform_admin = "admin" in roles
    u.roles = frozenset(roles)
    u.email = "ops@example.com"
    u.has_role.side_effect = lambda *r, portfolio=None: bool(frozenset(roles).intersection(r))
    u.entitled_portfolios.return_value = None
    return u


def _post(app, roles, body, result=None):
    import dashboard.blueprints.ops as ops
    calls = []

    def fake_decide(**kw):
        calls.append(kw)
        return result or {"ok": True, "status": "executed"}

    audit = mock.MagicMock()
    with mock.patch("core.auth.current_user", _user(roles)), \
         mock.patch.object(ops, "current_user", _user(roles)), \
         mock.patch("core.orchestrator.service.decide", fake_decide), \
         mock.patch.object(ops, "write_audit_event", audit), \
         mock.patch.object(ops, "_chat_scope_llcs", lambda: None), \
         mock.patch.object(ops, "_orchestrator_launchers", lambda: "launchers"):
        r = app.test_client().post("/api/chat/actions/7/decide", json=body)
    return r, calls, audit


def test_field_ops_may_approve(app):
    r, calls, audit = _post(app, ["field_ops"], {"decision": "approve"})
    assert r.status_code == 200
    assert calls[0]["approve"] is True and calls[0]["action_id"] == 7
    assert calls[0]["roles"] == {"field_ops"} and calls[0]["actor"] == "ops@example.com"
    assert calls[0]["launchers"] == "launchers"
    assert audit.call_args[0][0] == "orchestrator_action"


def test_finance_may_not_decide(app):
    r, calls, _ = _post(app, ["finance"], {"decision": "approve"})
    assert r.status_code == 403 and calls == []


def test_reject_is_passed_through(app):
    r, calls, _ = _post(app, ["admin"], {"decision": "reject"},
                        result={"ok": True, "status": "rejected"})
    assert r.status_code == 200 and calls[0]["approve"] is False


@pytest.mark.parametrize("body", [{}, {"decision": "auto"}, {"decision": True}])
def test_a_bad_decision_is_400_and_reaches_nothing(app, body):
    r, calls, _ = _post(app, ["admin"], body)
    assert r.status_code == 400 and calls == []


@pytest.mark.parametrize("result,code", [
    ({"ok": False, "status": "missing", "error": "no such action"}, 404),
    ({"ok": False, "status": "executed", "error": "not waiting"}, 409),
    ({"ok": False, "status": "blocked", "error": "no longer allowed"}, 409),
    ({"ok": False, "status": "failed", "error": "boom"}, 409),
])
def test_outcome_status_codes(app, result, code):
    r, _, _ = _post(app, ["admin"], {"decision": "approve"}, result=result)
    assert r.status_code == code and r.get_json()["status"] == result["status"]


def test_caller_roles_reports_only_held_roles(app, monkeypatch):
    import dashboard.blueprints.ops as ops
    with app.test_request_context(), mock.patch.object(ops, "current_user",
                                                       _user(["field_ops", "analyst"])):
        assert ops._caller_roles() == {"field_ops", "analyst"}
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "0")
    with app.test_request_context():
        assert ops._caller_roles() == {"admin"}
