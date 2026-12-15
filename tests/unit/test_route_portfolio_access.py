"""Portfolio access is default-deny.

A deployment can hold portfolios that belong to different owners. A role
granted on ONE portfolio must therefore open only the routes that narrow what
they read and write to that portfolio; every other route is tenant-wide and
needs a role held globally.

Found 2026-12-14: 34 of 146 dashboard routes applied the portfolio filter and
the rest accepted a portfolio grant anyway, because ``has_role`` with no
portfolio unions every grant. A user who was admin on one portfolio could
approve an O&M agent proposal on another portfolio's ticket, read every run's
output and every AP invoice, and launch any agent tenant-wide.

Names are synthetic: Pine Hollow Solar LLC is in ``port_a``, Cedar Homes
Portfolio in ``port_b``.
"""
from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask, url_for

from core.auth import (
    ACCESS_GLOBAL,
    ACCESS_PORTFOLIO,
    ACCESS_SELF,
    DashboardUser,
    portfolios_in_scope,
)

ROOT = Path(__file__).resolve().parents[2]
PINE = "Pine Hollow Solar LLC"       # port_a
CEDAR = "Cedar Homes Portfolio"      # port_b
PORTFOLIO_LLCS = {"port_a": {PINE}, "port_b": {CEDAR}}

#: Names a route body uses to narrow itself to the caller's portfolios.
SCOPE_HELPERS = ("_request_scope_llcs", "_pf_filter", "_chat_scope_llcs",
                 "_caller_scope_llcs", "_llc_in_scope", "_incident_in_scope",
                 "_ticket_denied", "_scope_ok", "portfolios_in_scope")

#: Routes any role holder may use because they touch only the caller's own
#: records. Adding one is a reviewed decision, so the list is pinned.
SELF_ROUTES = {"ops.api_get_prompts", "ops.api_put_prompts"}


def _user(global_roles=(), portfolio_roles=None):
    return DashboardUser(
        id=7, email="someone@example.com", display_name="Someone",
        roles=frozenset(global_roles),
        portfolio_roles={p: frozenset(r) for p, r in (portfolio_roles or {}).items()})


#: Every role, on port_b only: the strongest user who is still not global.
CEDAR_ONLY = _user(portfolio_roles={
    "port_b": {"admin", "finance", "field_ops", "analyst"}})


@pytest.fixture(scope="module")
def app():
    from dashboard.blueprints.admin import admin_bp
    from dashboard.blueprints.ap import ap_bp
    from dashboard.blueprints.finance import finance_bp
    from dashboard.blueprints.om import om_bp
    from dashboard.blueprints.ops import ops_bp
    from dashboard.blueprints.performance import performance_bp
    from dashboard.blueprints.terms_ingest import terms_ingest_bp

    application = Flask(__name__)
    application.config.update(TESTING=True, SERVER_NAME="dashboard.test")
    application.secret_key = "route-access-test-secret"
    for bp in (admin_bp, ap_bp, finance_bp, om_bp, ops_bp, performance_bp,
               terms_ingest_bp):
        application.register_blueprint(bp)
    return application


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch):
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")
    monkeypatch.setattr("dashboard.scope._portfolio_llcs",
                        lambda pf: None if not pf or pf == "all"
                        else set(PORTFOLIO_LLCS.get(pf, set())))


def _as(user):
    """Log *user* in for both the decorator and the scope helpers."""
    stack = mock.patch("core.auth.current_user", user)
    stack2 = mock.patch("dashboard.scope.current_user", user)

    class _Both:
        def __enter__(self):
            stack.start()
            stack2.start()

        def __exit__(self, *exc):
            stack2.stop()
            stack.stop()

    return _Both()


def _routes(app):
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        yield rule, app.view_functions[rule.endpoint]


# ── What a grant is worth ───────────────────────────────────────────────────

def test_a_global_role_is_that_role_on_every_portfolio():
    user = _user(global_roles={"finance"})
    assert portfolios_in_scope(user, ("admin", "finance")) is None


def test_a_portfolio_grant_covers_only_its_portfolio():
    assert portfolios_in_scope(CEDAR_ONLY, ("finance",)) == {"port_b"}


def test_scope_follows_the_role_the_route_needs_not_any_grant():
    """Analyst on one portfolio and finance on another is finance on one."""
    user = _user(portfolio_roles={"port_a": {"analyst"}, "port_b": {"finance"}})
    assert portfolios_in_scope(user, ("admin", "finance")) == {"port_b"}
    assert portfolios_in_scope(user, ("analyst",)) == {"port_a"}
    assert portfolios_in_scope(user, ("field_ops",)) == set()


def test_a_global_role_of_another_kind_grants_nothing_here():
    user = _user(global_roles={"analyst"}, portfolio_roles={"port_b": {"finance"}})
    assert portfolios_in_scope(user, ("finance",)) == {"port_b"}


def test_platform_admin_is_every_portfolio():
    assert portfolios_in_scope(_user(global_roles={"admin"}), ("finance",)) is None


# ── Every route declares what a portfolio grant is worth ────────────────────

def test_every_blueprint_route_is_gated(app):
    ungated = sorted(rule.endpoint for rule, view in _routes(app)
                     if getattr(view, "_sipp_access", None) is None)
    assert not ungated, f"routes with no require_role / require_global_role: {ungated}"


def test_a_portfolio_route_narrows_itself_to_the_callers_portfolios(app):
    """Declaring access=ACCESS_PORTFOLIO lets a portfolio grant in, so the body
    must apply a scope helper. Without this pairing the declaration alone
    would reopen the hole."""
    unscoped = []
    for rule, view in _routes(app):
        if view._sipp_access != ACCESS_PORTFOLIO:
            continue
        body = inspect.getsource(inspect.unwrap(view))
        if not any(h in body for h in SCOPE_HELPERS):
            unscoped.append(rule.endpoint)
    assert not unscoped, (
        f"ACCESS_PORTFOLIO routes that apply no portfolio scope: {sorted(set(unscoped))}")


def test_self_routes_are_the_reviewed_list(app):
    found = {rule.endpoint for rule, view in _routes(app)
             if view._sipp_access == ACCESS_SELF}
    assert found == SELF_ROUTES


def test_a_one_portfolio_user_is_refused_on_every_tenant_wide_route(app):
    """The sweep: holding every role on one portfolio opens no ACCESS_GLOBAL
    route, for any method. The refusal comes from the decorator, before the
    route body can read or write anything."""
    client = app.test_client()
    let_in, checked = [], 0
    with app.app_context():
        targets = []
        for rule, view in _routes(app):
            if view._sipp_access != ACCESS_GLOBAL:
                continue
            url = url_for(rule.endpoint, _external=False,
                          **{arg: 1 for arg in rule.arguments})
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                targets.append((method, url, rule.endpoint))
    with _as(CEDAR_ONLY):
        for method, url, endpoint in targets:
            resp = client.open(url, method=method, json={})
            checked += 1
            if resp.status_code != 403:
                let_in.append((method, url, resp.status_code))
    assert checked > 80, f"only {checked} tenant-wide routes found: the sweep is not looking"
    assert not let_in, f"a one-portfolio user reached tenant-wide routes: {let_in}"


def test_launching_an_agent_needs_a_global_admin(app):
    """An agent run covers every portfolio in the deployment."""
    assert app.view_functions["ops.api_execute"]._sipp_access == ACCESS_GLOBAL
    assert app.view_functions["ap.api_ap_fetch_mail"]._sipp_access == ACCESS_GLOBAL


def test_app_level_routes_are_public_or_gated():
    """dashboard/app.py is not imported here (it builds the whole app), so its
    routes are checked from source: each is a known public page or gated."""
    import ast
    public = {"google_oauth_callback", "login_page", "api_auth_login",
              "api_auth_login_local", "api_auth_logout", "health", "api_auth_me",
              "api_auth_csrf_token", "index"}
    tree = ast.parse((ROOT / "dashboard" / "app.py").read_text())
    ungated = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        decorators = [ast.unparse(d) for d in node.decorator_list]
        if not any(".route(" in d for d in decorators):
            continue
        gated = any(d.startswith(("require_role(", "require_global_role("))
                    for d in decorators)
        if not gated and node.name not in public:
            ungated.append(node.name)
    assert not ungated, f"app.py routes that are neither public nor gated: {ungated}"


# ── O&M tickets: an action on a ticket needs the role on its portfolio ──────

class _Conn:
    """om_db stand-in: tickets 1 (Pine Hollow) and 2 (Cedar Homes), proposals
    11 and 12 on them, ticket 3 with no site."""
    TICKETS = {1: PINE, 2: CEDAR, 3: None}
    PROPOSALS = {11: 1, 12: 2}

    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def commit(self):
        self.log.append(("COMMIT", ()))

    def rollback(self):
        pass

    def close(self):
        pass

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        self.log.append((flat, tuple(params or ())))
        cur = mock.MagicMock()
        cur.fetchone.return_value = None
        cur.fetchall.return_value = []
        if flat.startswith("SELECT s.project_co FROM incident_tracker"):
            iid = params[0]
            cur.fetchone.return_value = (
                {"project_co": self.TICKETS[iid]} if iid in self.TICKETS else None)
        elif flat.startswith("SELECT incident_id FROM agent_proposals"):
            pid = params[0]
            cur.fetchone.return_value = (
                {"incident_id": self.PROPOSALS[pid]} if pid in self.PROPOSALS else None)
        elif "FROM agent_proposals p JOIN incident_tracker" in flat:
            cur.fetchall.return_value = [
                {"proposal_id": 11, "incident_id": 1, "project_co": PINE},
                {"proposal_id": 12, "incident_id": 2, "project_co": CEDAR},
                {"proposal_id": 13, "incident_id": 3, "project_co": None}]
        return cur


@pytest.fixture()
def om_log(monkeypatch):
    import dashboard.blueprints.om as om
    log: list = []
    monkeypatch.setattr(om, "get_connection", lambda name: _Conn(log))
    monkeypatch.setattr("core.om_case.summary.index_closed_case", lambda iid: None)
    return log


def _writes(log):
    return [sql for sql, _ in log if sql.startswith(("UPDATE", "INSERT", "DELETE"))]


CEDAR_FIELD_OPS = _user(portfolio_roles={"port_b": {"admin", "field_ops"}})
GLOBAL_FIELD_OPS = _user(global_roles={"field_ops"})


def test_proposals_list_shows_only_the_callers_portfolio(app, om_log):
    with _as(CEDAR_FIELD_OPS):
        resp = app.test_client().get("/api/om/agent/proposals")
    assert resp.status_code == 200
    assert [p["proposal_id"] for p in resp.get_json()["proposals"]] == [12]


def test_a_global_role_sees_every_proposal_including_unowned_tickets(app, om_log):
    with _as(GLOBAL_FIELD_OPS):
        resp = app.test_client().get("/api/om/agent/proposals")
    assert [p["proposal_id"] for p in resp.get_json()["proposals"]] == [11, 12, 13]


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_deciding_another_portfolios_proposal_changes_nothing(app, om_log, decision):
    """The hole: admin on one portfolio approved a vendor draft, a transition
    or an AP link on another portfolio's ticket."""
    with _as(CEDAR_FIELD_OPS):
        resp = app.test_client().post("/api/om/agent/proposals/11/decide",
                                      json={"decision": decision})
    assert resp.status_code == 404
    assert _writes(om_log) == [], "a refused decision must not claim or change the row"


def test_an_unknown_and_an_out_of_scope_proposal_answer_alike(app, om_log):
    with _as(CEDAR_FIELD_OPS):
        client = app.test_client()
        other = client.post("/api/om/agent/proposals/11/decide", json={"decision": "reject"})
        missing = client.post("/api/om/agent/proposals/999/decide", json={"decision": "reject"})
    assert (other.status_code, other.get_json()) == (missing.status_code, missing.get_json())


def test_rejecting_a_proposal_in_the_callers_portfolio_is_allowed(app, om_log):
    with _as(CEDAR_FIELD_OPS):
        app.test_client().post("/api/om/agent/proposals/12/decide",
                               json={"decision": "reject"})
    assert any(sql.startswith("UPDATE agent_proposals SET status = 'rejected'")
               for sql in _writes(om_log))


@pytest.mark.parametrize("action", ["close", "dispatch", "redispatch"])
def test_ticket_actions_on_another_portfolio_are_refused(app, om_log, monkeypatch, action):
    import dashboard.blueprints.om as om
    ran = []
    monkeypatch.setattr(om.subprocess, "run", lambda *a, **k: ran.append(a))
    with _as(CEDAR_FIELD_OPS):
        resp = app.test_client().post("/api/om/dispatch",
                                      json={"incident_id": 1, "action": action})
    assert resp.status_code == 404
    assert ran == [], "no dispatch script may start for a refused ticket"
    assert _writes(om_log) == []


def test_a_ticket_with_no_site_is_not_this_callers(app, om_log):
    """It is the HOME portfolio's (tests/unit/test_restricted_portfolios.py),
    which a user granted only port_b does not hold."""
    with _as(CEDAR_FIELD_OPS):
        resp = app.test_client().post("/api/om/dispatch",
                                      json={"incident_id": 3, "action": "close"})
    assert resp.status_code == 404 and _writes(om_log) == []


def test_closing_a_ticket_in_the_callers_portfolio_works(app, om_log):
    with _as(CEDAR_FIELD_OPS):
        resp = app.test_client().post("/api/om/dispatch",
                                      json={"incident_id": 2, "action": "close"})
    assert resp.status_code == 200 and resp.get_json()["status"] == "CLOSED"


def test_case_file_run_and_status_refuse_another_portfolios_ticket(app, om_log, monkeypatch):
    import dashboard.blueprints.om as om
    launched = []
    monkeypatch.setattr(om, "launch_case_agent_run",
                        lambda *a, **k: launched.append(a) or ({}, 202))
    with _as(CEDAR_FIELD_OPS):
        client = app.test_client()
        case = client.get("/api/om/agent/case/1")
        run = client.post("/api/om/agent/run", json={"incident_id": 1})
        status = client.get("/api/om/agent/run/status?incident_id=1&trigger_key=k")
    assert (case.status_code, run.status_code, status.status_code) == (404, 404, 404)
    assert launched == [], "no case-agent run may be queued for a refused ticket"


# ── Chat orchestrator: per-action scope, and reject is a decision too ───────

class _OmConn:
    SITES = {10: PINE, 20: CEDAR}
    TICKETS = {1: 10, 2: 20}

    def execute(self, sql, params=()):
        cur = mock.MagicMock()
        cur.fetchone.return_value = None
        if "FROM site_registry" in sql:
            llc = self.SITES.get(params[0])
            cur.fetchone.return_value = {"project_co": llc} if llc else None
        elif "FROM incident_tracker" in sql:
            site = self.TICKETS.get(params[0])
            cur.fetchone.return_value = (
                {"incident_id": params[0], "site_id": site, "status": "MONITORING"}
                if site else None)
        return cur


def _ctx(action_scope=None, scope_llcs=None, **kw):
    from core.orchestrator.policy import PolicyContext
    return PolicyContext(roles={"admin", "field_ops"}, om_conn=_OmConn(),
                         scope_llcs=scope_llcs, action_scope=action_scope, **kw)


def test_reject_scope_is_the_actions_target():
    from core.orchestrator.policy import targets_in_scope
    ctx = _ctx(scope_llcs={CEDAR})
    assert targets_in_scope("run_case_agent", {"incident_id": 2}, ctx)
    assert not targets_in_scope("run_case_agent", {"incident_id": 1}, ctx)
    assert not targets_in_scope("dispatch_incidents", {"incident_ids": [2, 1]}, ctx)
    assert not targets_in_scope("run_case_agent", {"incident_id": 999}, ctx)
    assert not targets_in_scope("run_agent", {"agent": "ar_checker", "flags": {}}, ctx)


def test_a_full_scope_caller_may_decide_anything():
    from core.orchestrator.policy import targets_in_scope
    assert targets_in_scope("run_agent", {"agent": "ar_checker", "flags": {}}, _ctx())
    assert targets_in_scope("run_case_agent", {"incident_id": 1}, _ctx())


def test_action_scope_is_asked_with_the_actions_own_roles():
    from core.orchestrator.actions import ACTIONS
    from core.orchestrator.policy import targets_in_scope
    asked = []

    def scope(roles):
        asked.append(roles)
        return {CEDAR}

    ctx = _ctx(action_scope=scope, scope_llcs=None)
    assert not targets_in_scope("dispatch_incidents", {"incident_ids": [1]}, ctx)
    assert asked and set(asked) == {tuple(ACTIONS["dispatch_incidents"].roles)}


def test_a_scoped_caller_cannot_have_an_agent_run_proposed():
    from core.orchestrator.actions import ProposedAction
    from core.orchestrator.policy import evaluate
    ctx = _ctx(scope_llcs={CEDAR}, runnable_agents={"ar_checker": set()})
    decision = evaluate(ProposedAction("run_agent", {"agent": "ar_checker", "flags": {}}), ctx)
    assert not decision.allowed and "every portfolio" in decision.blocked_reason


def test_rejecting_another_portfolios_chat_action_is_refused(monkeypatch):
    from core.orchestrator import service
    rejected = []
    monkeypatch.setattr(service.store, "get_action", lambda conn, aid: {
        "action_id": aid, "action": "run_case_agent", "status": "proposed",
        "args": '{"incident_id": 1}'})
    monkeypatch.setattr(service.store, "reject",
                        lambda conn, aid, actor: rejected.append(aid) or True)
    out = service.decide(
        action_id=5, approve=False, actor="someone@example.com",
        roles={"field_ops"}, scope_llcs={CEDAR}, runnable_agents={}, launchers=None,
        conns={"office_manager": object(), "om": _OmConn()}, cfg={})
    assert out == {"ok": False, "status": "missing", "error": "no such action"}
    assert rejected == []


# ── "Dispatch THIS ticket" dispatches this ticket ───────────────────────────

@pytest.fixture(scope="module")
def dispatch():
    sys.path.insert(0, str(ROOT))
    path = ROOT / "modules" / "om-manager" / "scripts" / "3-dispatch.py"
    spec = importlib.util.spec_from_file_location("_om_dispatch_scope", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_om_dispatch_scope"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_force_dispatch_hands_on_only_the_named_tickets(dispatch, monkeypatch):
    """It used to promote the named tickets and then dispatch the WHOLE queue,
    so approving one ticket mailed the vendors of every other pending ticket,
    in any portfolio."""
    seen = {}
    monkeypatch.setattr(dispatch, "dispatch_high_priority",
                        lambda gmail, conn, config, dry_run=False, only_ids=None:
                        seen.update(only_ids=only_ids) or 1)
    monkeypatch.setattr(dispatch, "find_vendor_for_incident",
                        lambda conn, inc: {"company_name": "Glint Wash",
                                           "dispatch_email": "ops@glint.example"})

    class Conn:
        def execute(self, sql, params=()):
            cur = mock.MagicMock()
            cur.fetchone.return_value = {
                "incident_id": params[0], "status": "BATCH_QUEUE", "site_id": 20,
                "ae_site_name": "Cedar Homes", "ae_inverter_name": "SITE"}
            return cur

        def commit(self):
            pass

    dispatch.force_dispatch_incidents(None, Conn(), {"mode": "test"}, [2])
    assert seen == {"only_ids": [2]}


def test_dispatch_selection_honours_only_ids(dispatch):
    src = inspect.getsource(dispatch.dispatch_high_priority)
    assert "only_ids is not None" in src and 'inc["incident_id"] in wanted' in src
