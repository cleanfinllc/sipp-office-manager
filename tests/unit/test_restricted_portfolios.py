"""Segregated portfolios in ONE deployment.

A deployment can hold a portfolio that belongs to a different owner from the
rest. Marked ``"access": "restricted"`` in portfolios.json, it is seen only by
people granted a role ON it: a global role, a platform admin and the API key
do not reach it. Everyone else keeps the deployment as it was, minus that
portfolio, which needs a second fact: records no entity owns (the shared
mailbox, a bill naming no LLC, a ticket with no site, a run log) belong to the
HOME portfolio and stay visible to whoever holds it.

Names are synthetic. ``port_a`` (Heliodyne Holdings: Pine Hollow Solar LLC and
Maplewood Solar LLC, AlsoEnergy) is the ordinary portfolio and the home;
``port_b`` (Cedar Homes Holdings: Cedar Homes Portfolio, a residential entity
on its own monitoring and storage providers) is restricted.

  OPERATOR   global finance/field_ops/analyst, no grant on port_b
  OWNER      global admin with an explicit grant on port_b
  ADMIN      global admin with no grant on port_b
  GUEST      roles on port_b only
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from flask import Flask, jsonify

import core.portfolio as pf
from core.auth import (
    ACCESS_PORTFOLIO,
    DashboardUser,
    global_scope,
    portfolios_in_scope,
    require_role,
)
from core.portfolio import (
    LlcScope,
    for_shared_audience,
    identifying_terms,
    is_complement_scope,
    scope_allows,
    text_matcher,
    withhold_lines,
)

ROOT = Path(__file__).resolve().parents[2]
PINE = "Pine Hollow Solar LLC"
MAPLE = "Maplewood Solar LLC"
CEDAR = "Cedar Homes Portfolio"

PORTFOLIOS = {"portfolios": [
    {"id": "port_a", "legal_name": "Heliodyne Holdings LLC", "short_name": "Heliodyne"},
    {"id": "port_b", "legal_name": "Cedar Homes Holdings LLC", "short_name": "Cedar Homes",
     "access": "restricted"},
]}
ENTITIES = {"entities": [
    {"id": "e1", "legal_name": PINE, "short_name": "Pine Hollow", "portfolio_id": "port_a",
     "invoice_name_aliases": ["Pine Hollow Solar"], "monitoring_provider": "alsoenergy"},
    {"id": "e2", "legal_name": MAPLE, "short_name": "Maplewood", "portfolio_id": "port_a",
     "monitoring_provider": "alsoenergy"},
    {"id": "e3", "legal_name": CEDAR, "short_name": "CHP", "portfolio_id": "port_b",
     "invoice_name_aliases": ["Cedar Homes"], "monitoring_provider": "sunmeter",
     "storage": {"provider": "voltbank", "assets": [{"name": "Homecell 3"}]}},
]}
SITES = {"sites": [
    {"id": "s1", "entity_id": "e1", "display_name": "Pine Hollow Civic Annex",
     "monitoring_system_name": "Pine Hollow - Civic Annex"},
    {"id": "s3", "entity_id": "e3", "display_name": "Cedar Homes Rooftops",
     "monitoring_system_name": None},
]}
OWNERS = {"ok": True, "site": {1: PINE, 2: MAPLE, 3: CEDAR}, "ae_site": {"Pine Hollow - Civic Annex": PINE},
          "storage": {9: CEDAR}, "llcs": {PINE, MAPLE, CEDAR}}


def _user(global_roles=(), portfolio_roles=None):
    return DashboardUser(
        id=7, email="someone@example.com", display_name="Someone",
        roles=frozenset(global_roles),
        portfolio_roles={p: frozenset(r) for p, r in (portfolio_roles or {}).items()})


OPERATOR = _user(global_roles={"finance", "field_ops", "analyst"})
ADMIN = _user(global_roles={"admin"})
OWNER = _user(global_roles={"admin"}, portfolio_roles={"port_b": {"admin"}})
GUEST = _user(portfolio_roles={"port_b": {"admin", "finance", "field_ops", "analyst"}})


@pytest.fixture(autouse=True)
def two_owners(monkeypatch):
    """One ordinary portfolio and one restricted, from synthetic config."""
    files = {"entities.json": ENTITIES, "sites.json": SITES, "portfolios.json": PORTFOLIOS}
    monkeypatch.setattr(pf, "_load_json", lambda path: files[Path(path).name])
    monkeypatch.setattr(pf, "_portfolio_config", lambda: PORTFOLIOS)
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")
    import dashboard.scope as scope
    monkeypatch.setattr(scope, "_portfolio_llcs", lambda p: (
        None if not p or p == "all" else
        {e["legal_name"] for e in ENTITIES["entities"] if e["portfolio_id"] == p}))
    monkeypatch.setattr(scope, "_owners", lambda: OWNERS)


def _as(user, api_key=False):
    """A request context with *user* logged in (or the API key session)."""
    import dashboard.scope as scope

    app = Flask(__name__)
    app.secret_key = "restricted-portfolio-test"
    ctx = app.test_request_context("/")
    patches = [mock.patch("core.auth.current_user", user),
               mock.patch("dashboard.scope.current_user", user),
               mock.patch.object(scope, "flask_session", {"api_key_auth": api_key})]

    class _Ctx:
        def __enter__(self):
            ctx.push()
            for p in patches:
                p.start()

        def __exit__(self, *exc):
            for p in reversed(patches):
                p.stop()
            ctx.pop()

    return _Ctx()


# ── who reaches a restricted portfolio ────────────────────────────────────────

def test_a_global_role_does_not_reach_a_restricted_portfolio():
    assert portfolios_in_scope(OPERATOR, ("finance",)) == {"port_a"}


def test_a_platform_admin_does_not_reach_it_either():
    assert portfolios_in_scope(ADMIN, ("admin", "finance")) == {"port_a"}
    assert portfolios_in_scope(ADMIN, ("analyst",)) == {"port_a"}


def test_the_api_key_does_not_reach_it():
    assert global_scope() == {"port_a"}


def test_a_grant_on_the_portfolio_is_the_only_way_in():
    assert portfolios_in_scope(OWNER, ("admin", "finance")) is None
    # an admin's own grant there counts for any route, as admin does elsewhere
    assert portfolios_in_scope(OWNER, ("analyst",)) is None
    assert portfolios_in_scope(GUEST, ("finance",)) == {"port_b"}


def test_a_grant_of_another_role_there_does_not_open_this_route():
    analyst_there = _user(global_roles={"finance", "analyst"},
                          portfolio_roles={"port_b": {"analyst"}})
    assert portfolios_in_scope(analyst_there, ("finance",)) == {"port_a"}
    assert portfolios_in_scope(analyst_there, ("analyst",)) is None


def test_without_a_restricted_portfolio_a_global_role_is_everything(monkeypatch):
    monkeypatch.setattr(pf, "_portfolio_config", lambda: {"portfolios": [
        {"id": "port_a"}, {"id": "port_b"}]})
    assert portfolios_in_scope(OPERATOR, ("finance",)) is None
    assert global_scope() is None


# ── the home portfolio ────────────────────────────────────────────────────────

def test_home_is_the_only_unrestricted_portfolio():
    assert pf.home_portfolio_id() == "port_a"


def test_home_can_be_named_and_is_undefined_between_several(monkeypatch):
    several = {"portfolios": [{"id": "port_a"}, {"id": "port_b"}, {"id": "port_c"}]}
    monkeypatch.setattr(pf, "_portfolio_config", lambda: several)
    assert pf.home_portfolio_id() is None
    monkeypatch.setattr(pf, "_portfolio_config", lambda: {**several, "home_portfolio": "port_c"})
    assert pf.home_portfolio_id() == "port_c"


# ── route scope helpers ───────────────────────────────────────────────────────

def _probe_app():
    import dashboard.scope as scope

    app = Flask(__name__)
    app.secret_key = "restricted-portfolio-test"

    @app.route("/probe")
    @require_role("admin", "finance", "field_ops", "analyst", access=ACCESS_PORTFOLIO)
    def probe():
        rows = [{"id": 1, "project_co": PINE}, {"id": 2, "project_co": CEDAR},
                {"id": 3, "project_co": None}, {"id": 4, "project_co": "Unregistered Co"}]
        return jsonify({
            "rows": [r["id"] for r in scope._pf_filter(rows)],
            "cedar": scope._llc_in_scope(CEDAR), "pine": scope._llc_in_scope(PINE),
            "unowned": scope._llc_in_scope(None),
            "cedar_site": scope._site_visible(3), "cedar_storage": scope._storage_visible(9),
            "unknown_storage": scope._storage_visible(404),
            "pack_b": scope._portfolio_visible("port_b"),
            "pack_all": scope._portfolio_visible("all_portfolios"),
            "full": scope._has_full_data_access()})
    return app


def _probe(user, query="", api_key=False):
    import dashboard.scope as scope

    app = _probe_app()
    with mock.patch("core.auth.current_user", user), \
            mock.patch("dashboard.scope.current_user", user), \
            mock.patch("core.auth.flask_session", {"api_key_auth": api_key}), \
            mock.patch.object(scope, "flask_session", {"api_key_auth": api_key}):
        return app.test_client().get("/probe" + query)


def test_the_operator_keeps_everything_except_the_restricted_portfolio():
    got = _probe(OPERATOR).get_json()
    assert got == {"rows": [1, 3, 4], "cedar": False, "pine": True, "unowned": True,
                   "cedar_site": False, "cedar_storage": False, "unknown_storage": False,
                   "pack_b": False, "pack_all": False, "full": False}


def test_a_platform_admin_without_the_grant_is_treated_the_same():
    got = _probe(ADMIN).get_json()
    assert got["rows"] == [1, 3, 4] and got["cedar"] is False and got["full"] is False


def test_the_api_key_is_treated_the_same():
    got = _probe(SimpleNamespace(is_authenticated=False), api_key=True).get_json()
    assert got["rows"] == [1, 3, 4] and got["cedar"] is False and got["full"] is False


def test_the_owner_sees_all_of_it():
    got = _probe(OWNER).get_json()
    assert got == {"rows": [1, 2, 3, 4], "cedar": True, "pine": True, "unowned": True,
                   "cedar_site": True, "cedar_storage": True, "unknown_storage": True,
                   "pack_b": True, "pack_all": True, "full": True}


def test_a_guest_of_the_restricted_portfolio_sees_only_it():
    got = _probe(GUEST).get_json()
    # ownerless records are the HOME portfolio's, which the guest does not hold
    assert got["rows"] == [2] and got["cedar"] is True and got["pine"] is False
    assert got["unowned"] is False and got["pack_b"] is True and got["pack_all"] is False


@pytest.mark.parametrize("user,api_key", [(OPERATOR, False), (ADMIN, False),
                                          (SimpleNamespace(is_authenticated=False), True)])
def test_naming_the_restricted_portfolio_is_refused(user, api_key):
    assert _probe(user, "?portfolio=port_b", api_key=api_key).status_code == 403
    assert _probe(user, "?portfolio=port_a", api_key=api_key).status_code == 200


def test_the_owner_may_name_it():
    resp = _probe(OWNER, "?portfolio=port_b")
    assert resp.status_code == 200 and resp.get_json()["rows"] == [2]


def test_narrowing_to_the_home_portfolio_keeps_ownerless_records():
    assert _probe(OWNER, "?portfolio=port_a").get_json()["rows"] == [1, 3, 4]


def test_an_unreadable_registry_never_turns_a_name_into_nobodys(monkeypatch):
    """"Unregistered, so it is the home portfolio's" needs the registry to
    have been READ. Unreadable, a named owner is someone else's."""
    import dashboard.scope as scope
    monkeypatch.setattr(scope, "_owners", lambda: {
        "ok": False, "site": {}, "ae_site": {}, "storage": {}, "llcs": set()})
    got = _probe(OPERATOR).get_json()
    assert got["rows"] == [1, 3]          # row 4's name could not be checked
    assert got["cedar_site"] is True      # an id with no known owner is ownerless ...
    assert got["cedar"] is False          # ... but the NAME is never let through


# ── text that has no owner column ─────────────────────────────────────────────

def test_identifying_terms_cover_names_sites_assets_and_exclusive_providers():
    terms = identifying_terms({CEDAR})
    assert {CEDAR, "Cedar Homes", "Cedar Homes Rooftops", "Homecell 3",
            "Cedar Homes Holdings LLC", "sunmeter", "voltbank"} <= terms
    assert "CHP" not in terms                 # under four characters matches too much
    assert "alsoenergy" not in terms          # a provider the others use too


def test_a_shared_provider_is_not_a_term_and_a_partial_portfolio_is_not_named():
    terms = identifying_terms({PINE})
    assert "alsoenergy" not in terms          # Maplewood uses it as well
    assert "Heliodyne" not in terms           # the portfolio has another member


RUN = {"id": 5, "agent_key": "infra_check", "status": "success",
       "headline": "All credentials healthy",
       "stdout_tail": "alsoenergy token: OK\nsunmeter token: OK\n"
                      "Cedar  Homes rooftops: 12 kWh\nPine Hollow: 480 kWh",
       "key_findings": ["voltbank API reachable", "Gmail reachable"],
       "action_items": []}


def test_the_operator_reads_a_run_without_the_lines_that_name_it():
    import dashboard.scope as scope
    with _as(OPERATOR):
        got = scope._redact_run(RUN)
    assert got["stdout_tail"] == ("alsoenergy token: OK\nPine Hollow: 480 kWh\n"
                                  "[2 line(s) withheld: restricted portfolio]")
    assert got["key_findings"] == ["Gmail reachable"]
    assert got["headline"] == RUN["headline"] and got["status"] == "success"
    assert RUN["key_findings"] == ["voltbank API reachable", "Gmail reachable"]   # not mutated


def test_the_owner_reads_the_run_whole():
    import dashboard.scope as scope
    with _as(OWNER):
        assert scope._redact_run(RUN) == RUN


def test_run_readers_in_the_dashboard_go_through_the_screen():
    """Every route that returns a run's text applies _redact_run."""
    ops = (ROOT / "dashboard/blueprints/ops.py").read_text()
    app_py = (ROOT / "dashboard/app.py").read_text()
    for call in ("history.get_recent_runs(", "history.get_runs_for_agent(",
                 "history.get_last_run(key)"):
        line = next(ln for ln in ops.splitlines() if call in ln)
        assert "_redact_run" in line, line
    detail = ops[ops.index("def api_run_detail"):ops.index("def api_run_correlation")]
    assert "_redact_run(run)" in detail
    page = app_py[app_py.index("def run_detail_page"):][:400]
    assert "_redact_run(history.get_run(run_id))" in page


def test_withhold_lines_says_how_much_it_withheld():
    rx = text_matcher({"Cedar Homes"})
    assert withhold_lines("a\nb", rx) == "a\nb"
    assert withhold_lines("a\ncedar homes x", rx).endswith("[1 line(s) withheld: restricted portfolio]")
    assert text_matcher(set()) is None and withhold_lines("a", None) == "a"


# ── scope objects handed to the chat, the analyst and the orchestrator ────────

def test_llc_scope_reads_as_a_set_and_knows_what_is_left_out():
    scope = pf.scope_for_portfolios({"port_a"})
    assert scope == {PINE, MAPLE} and scope.unowned and scope.excluded == {CEDAR}
    assert is_complement_scope(scope)
    assert scope_allows(scope, PINE) and scope_allows(scope, None)
    assert scope_allows(scope, "Unregistered Co") and not scope_allows(scope, CEDAR)


def test_a_scope_without_the_home_portfolio_gets_no_ownerless_records():
    scope = pf.scope_for_portfolios({"port_b"})
    assert scope == {CEDAR} and not scope.unowned and not is_complement_scope(scope)
    assert scope_allows(scope, CEDAR) and not scope_allows(scope, None)
    assert not scope_allows(scope, PINE)


def test_plain_sets_keep_their_old_meaning():
    assert scope_allows(None, "anything") and scope_allows({PINE}, PINE)
    assert not scope_allows({PINE}, None) and not is_complement_scope({PINE})


def test_the_chat_scope_of_the_operator_is_everything_except():
    import dashboard.scope as scope
    with _as(OPERATOR):
        got = scope._chat_scope_llcs()
        action = scope._scope_llcs_for_roles(("field_ops",))
    assert got == {PINE, MAPLE} and is_complement_scope(got) and got.excluded == {CEDAR}
    assert is_complement_scope(action) and CEDAR not in action
    with _as(OWNER):
        assert scope._chat_scope_llcs() is None


EXCLUDED = {"llcs": {CEDAR}, "names": {CEDAR, "CHP", "Cedar Homes"}, "site_ids": {3},
            "storage_ids": {9}, "ae_site_names": {CEDAR}, "incident_ids": {70},
            "invoice_ids": {900}}


def test_the_analyst_drops_what_is_theirs_and_keeps_what_is_nobodys():
    from core.data_analyst import _drop_excluded_rows
    rx = text_matcher(identifying_terms({CEDAR}))
    costs = [{"project_co": PINE, "amount": 1}, {"project_co": CEDAR, "amount": 2},
             {"project_co": None, "amount": 3}]
    assert [r["amount"] for r in _drop_excluded_rows(costs, EXCLUDED, rx)] == [1, 3]
    bills = [{"billed_to_llc": "Cedar Homes"}, {"billed_to_llc": None},
             {"billed_to_llc": "Pine Hollow Solar"}]
    assert _drop_excluded_rows(bills, EXCLUDED, rx) == bills[1:]
    kpi = [{"site_id": 3, "kwh": 5}, {"site_id": 1, "kwh": 6}]
    assert _drop_excluded_rows(kpi, EXCLUDED, rx) == kpi[1:]
    bess = [{"storage_id": 9}, {"storage_id": 4}]
    assert _drop_excluded_rows(bess, EXCLUDED, rx) == bess[1:]


def test_a_row_is_dropped_when_any_owner_column_is_theirs():
    from core.data_analyst import _drop_excluded_rows
    rows = [{"project_co": None, "site_id": 3}, {"project_co": None, "site_id": 1}]
    assert _drop_excluded_rows(rows, EXCLUDED, None) == rows[1:]


def test_a_table_with_no_owner_column_is_screened_by_its_text():
    from core.data_analyst import _drop_excluded_rows
    rx = text_matcher(identifying_terms({CEDAR}))
    runs = [{"id": 1, "stdout_tail": "Pine Hollow: 480 kWh"},
            {"id": 2, "stdout_tail": "Homecell 3 SOC 80%"},
            {"id": 3, "stdout_tail": None}]
    assert [r["id"] for r in _drop_excluded_rows(runs, EXCLUDED, rx, ("office_manager", "runs"))] == [1, 3]


def test_po_match_ids_are_not_read_as_ar_invoice_ids():
    from core.data_analyst import _drop_excluded_rows
    rows = [{"invoice_id": 900, "po_number": "PO-1"}]
    assert _drop_excluded_rows(rows, EXCLUDED, None, ("ap", "po_match")) == rows
    assert _drop_excluded_rows(rows, EXCLUDED, None, ("ar", "ar_matches")) == []


def test_scope_names_carry_the_left_out_entities_aliases(monkeypatch):
    from core.orchestrator import service
    monkeypatch.setattr("core.config_loader.get_config", lambda name: ENTITIES)
    names = service._scope_names(pf.scope_for_portfolios({"port_a"}))
    assert "Pine Hollow Solar" in names and names.unowned
    assert scope_allows(names, "") and scope_allows(names, "Acme Pest")
    assert not scope_allows(names, "Cedar Homes") and not scope_allows(names, "CHP")
    assert service._scope_names(None) is None


class _Mail:
    def __init__(self):
        self.asked = []

    def fetch_messages(self, **kw):
        self.asked.append(kw)
        msg = lambda i, subject, sender: SimpleNamespace(      # noqa: E731
            message_id=f"m{i}", thread_id=f"t{i}", date="2026-12-01", from_=sender,
            to=["ops@example.com"], subject=subject)
        return SimpleNamespace(messages=[
            msg(1, "Invoice 48213A", "billing@glintwash.example"),
            msg(2, "Cedar Homes rooftop service report", "tech@glintwash.example"),
            msg(3, "Monthly statement", "noreply@voltbank.example")])


def test_mail_search_leaves_out_mail_that_names_a_left_out_entity():
    from core.orchestrator import lookups
    scope = pf.scope_for_portfolios({"port_a"})
    got = lookups.mail_search(_Mail(), "invoice", withhold=lookups.withheld_matcher(scope))
    assert [m["message_id"] for m in got] == ["m1"]
    assert len(lookups.mail_search(_Mail(), "invoice")) == 3
    assert lookups.withheld_matcher(None) is None
    assert lookups.withheld_matcher({PINE}) is None


def test_the_mail_tool_is_for_whoever_holds_the_home_portfolio():
    from core.orchestrator import registry
    mail = _Mail()
    home = registry.ToolContext(om_conn=None, ap_conn=None, mail_provider=mail,
                                scope_llcs=pf.scope_for_portfolios({"port_a"}))
    assert [m["message_id"] for m in registry._mail_search(home, {"query": "x"})["messages"]] == ["m1"]
    guest = registry.ToolContext(om_conn=None, ap_conn=None, mail_provider=mail,
                                 scope_llcs=pf.scope_for_portfolios({"port_b"}))
    assert "error" in registry._mail_search(guest, {"query": "x"})
    plain = registry.ToolContext(om_conn=None, ap_conn=None, mail_provider=mail,
                                 scope_llcs={PINE})
    assert "error" in registry._mail_search(plain, {"query": "x"})
    assert len(mail.asked) == 1


def test_live_powertrack_is_open_only_when_nothing_left_out_is_on_it(monkeypatch):
    from core.ae_analyst import _powertrack_open_to
    assert _powertrack_open_to(pf.scope_for_portfolios({"port_a"}))     # Cedar is on sunmeter
    assert not _powertrack_open_to(pf.scope_for_portfolios({"port_b"}))
    assert not _powertrack_open_to({PINE})
    on_ae = {"entities": [dict(e, monitoring_provider="alsoenergy") for e in ENTITIES["entities"]]}
    files = {"entities.json": on_ae, "sites.json": SITES}
    monkeypatch.setattr(pf, "_load_json", lambda path: files[Path(path).name])
    assert not _powertrack_open_to(pf.scope_for_portfolios({"port_a"}))


def test_a_session_that_keeps_powertrack_never_gets_the_raw_database_server():
    src = (ROOT / "core/ae_analyst.py").read_text()
    assert "if self.sipp_db_server_config is not None and allowed_llcs is None:" in src
    assert "_build_local_tools(allowed_llcs=allowed_llcs)" in src


# ── who may change who is on a restricted portfolio ──────────────────────────

class _Grants:
    def __init__(self, before):
        self.before = [{"portfolio_config_id": p, "role_name": r} for p, r in before]
        self.sql = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.sql.append(" ".join(sql.split()))
        cur = mock.MagicMock()
        cur.fetchall.return_value = self.before
        return cur


def _put_grants(user, body, before=(), api_key=False):
    import dashboard.blueprints.admin as admin

    app = Flask(__name__)
    app.secret_key = "restricted-portfolio-test"
    app.register_blueprint(admin.admin_bp)
    conn = _Grants(before)
    session = {"api_key_auth": api_key}
    with mock.patch("core.auth.current_user", user), \
            mock.patch.object(admin, "current_user", user), \
            mock.patch("core.auth.flask_session", session), \
            mock.patch.object(admin, "flask_session", session), \
            mock.patch.object(admin, "get_connection", lambda name: conn), \
            mock.patch.object(admin, "write_audit_event", lambda *a, **k: None):
        resp = app.test_client().put("/api/admin/users/9/portfolio-roles", json=body)
    writes = [s for s in conn.sql if s.startswith(("DELETE", "INSERT"))]
    return resp, writes


def test_an_admin_cannot_grant_a_restricted_portfolio_they_do_not_administer():
    resp, writes = _put_grants(ADMIN, {"port_b": ["analyst"]})
    assert resp.status_code == 403 and resp.get_json()["portfolios"] == ["port_b"]
    assert writes == []


def test_nor_can_the_api_key():
    resp, writes = _put_grants(SimpleNamespace(is_authenticated=False),
                               {"port_b": ["admin"]}, api_key=True)
    assert resp.status_code == 403 and writes == []


def test_nor_can_they_take_someone_off_it():
    resp, writes = _put_grants(ADMIN, {}, before=[("port_b", "admin")])
    assert resp.status_code == 403 and writes == []


def test_its_own_admin_can():
    resp, writes = _put_grants(OWNER, {"port_b": ["analyst"]})
    assert resp.status_code == 200 and len(writes) == 2


def test_other_grants_can_change_while_a_restricted_grant_is_left_as_it_is():
    resp, writes = _put_grants(ADMIN, {"port_a": ["finance"], "port_b": ["analyst"]},
                               before=[("port_b", "analyst")])
    assert resp.status_code == 200 and len(writes) == 3


def test_real_portfolio_ids_are_accepted():
    """The route read the TRACKED portfolios.json, so every real id was
    "unknown portfolio". It asks the resolver now."""
    resp, _ = _put_grants(OWNER, {"port_zz": ["analyst"]})
    assert resp.status_code == 400
    src = (ROOT / "dashboard/blueprints/admin.py").read_text()
    body = src[src.index("def api_admin_user_portfolio_roles_put"):]
    assert '"portfolios.json"' not in body[:1500]


# ── shared reports ────────────────────────────────────────────────────────────

def test_a_shared_report_leaves_the_restricted_portfolio_out():
    rows = [{"project_co": PINE}, {"project_co": CEDAR}, {"project_co": None}]
    assert for_shared_audience(rows) == [rows[0], rows[2]]


def test_the_weekly_workbook_fetches_for_the_shared_audience():
    """It is mailed to the shared operations group: each fetch that returns
    entity-owned rows goes through for_shared_audience."""
    tree = ast.parse((ROOT / "modules/om-manager/scripts/5-report.py").read_text())
    fetchers = {n.name: ast.unparse(n) for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name in (
                    "fetch_invoices", "fetch_site_registry", "fetch_open_invoice_issues",
                    "fetch_incidents")}
    assert len(fetchers) == 4
    for name, src in fetchers.items():
        assert "for_shared_audience(" in src, name


def test_scope_type_is_used_by_every_scope_helper():
    import dashboard.scope as scope
    with _as(GUEST):
        assert isinstance(scope._caller_scope_llcs(), LlcScope)
        assert isinstance(scope._request_scope_llcs(), LlcScope)
