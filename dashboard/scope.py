"""Portfolio-scope helpers — extracted from dashboard/app.py (Phase 8 RBAC).

Deny-by-default row scoping shared by every blueprint. No dependency on the Flask
app object, so it imports cleanly ahead of dashboard.app.
"""
import os
import structlog
from db.connection import get_connection
from flask import request as flask_request, session as flask_session
from flask_login import current_user

from core.auth import global_scope, portfolios_in_scope, route_roles
from core.portfolio import (
    LlcScope,
    home_portfolio_id,
    identifying_terms,
    restricted_llcs,
    text_matcher,
    withhold_lines,
)

logger = structlog.get_logger(__name__)

_PF_CACHE = {"ts": 0.0, "map": {}}

def _portfolio_llcs(config_id):
    """Map a portfolio config_id ('port_1') to its set of project_cos.
    Returns None (no filter) for missing/''/'all'. DB-backed, 60s cache."""
    if not config_id or config_id == "all":
        return None
    import time as _t
    if _t.time() - _PF_CACHE["ts"] > 60:
        try:
            with get_connection("om") as conn:
                rows = conn.execute(
                    "SELECT p.config_id, s.project_co FROM site_registry s "
                    "JOIN portfolios p ON p.portfolio_id = s.portfolio_id"
                ).fetchall()
            m = {}
            for r in rows:
                m.setdefault(r["config_id"], set()).add(r["project_co"])
            _PF_CACHE["map"] = m
            _PF_CACHE["ts"] = _t.time()
        except Exception:
            logger.exception("portfolio map load failed")
            return None
    return _PF_CACHE["map"].get(config_id, set())

def _entitled_portfolios():
    """Portfolios the caller may act on for the CURRENT route's roles.

    None = every portfolio; otherwise a set, possibly empty. Auth-off local
    dev is everything. The API key is a global admin with no grant of its
    own, so it reaches every portfolio that is not restricted. For a user,
    scope follows the route's roles, not "any grant": finance on one
    portfolio and analyst on another is finance on one.
    """
    if os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") == "0":
        return None
    if flask_session.get("api_key_auth"):
        return global_scope()
    if not current_user.is_authenticated:
        return set()
    return portfolios_in_scope(current_user, route_roles())

def _has_full_data_access() -> bool:
    """True when nothing is hidden from the caller: every portfolio is in
    scope. With a restricted portfolio in the deployment that is no longer
    "any admin" -- it is whoever was also granted that portfolio."""
    return _entitled_portfolios() is None

def _llcs_of(portfolios) -> LlcScope:
    """The entities of *portfolios* as an LlcScope: it also says whether the
    home portfolio is among them (ownerless records are then in scope) and
    which restricted entities are left out."""
    out: set = set()
    for p in (portfolios or set()):
        s = _portfolio_llcs(p)
        if s:
            out |= s
    return LlcScope(out, unowned=home_portfolio_id() in set(portfolios or ()),
                    excluded=restricted_llcs() - out)

def _hidden_llcs() -> set:
    """Restricted entities the caller may NOT see (empty for full scope)."""
    ent = _entitled_portfolios()
    if ent is None:
        return set()
    return set(restricted_llcs()) - set(_llcs_of(ent))

def _withhold(text):
    """*text* without the lines that name an entity hidden from the caller.
    Tenant-wide text (a run's output) has no owner column to filter on."""
    hidden = _hidden_llcs()
    if not hidden or not text:
        return text
    return withhold_lines(text, text_matcher(identifying_terms(hidden)))

_RUN_TEXT_FIELDS = ("headline", "full_summary", "stdout_tail", "stderr_tail", "intent")
_RUN_LIST_FIELDS = ("key_findings", "action_items")

def _redact_run(run):
    """A run record as the caller may read it. A run covers every portfolio,
    so for a caller with a restricted portfolio hidden its text loses the
    lines that name that portfolio's entities (names, sites, storage assets,
    providers only they use). Stopgap until runs are per portfolio."""
    hidden = _hidden_llcs()
    if not hidden or not isinstance(run, dict):
        return run
    rx = text_matcher(identifying_terms(hidden))
    if rx is None:
        return run
    out = dict(run)
    for k in _RUN_TEXT_FIELDS:
        if isinstance(out.get(k), str):
            out[k] = withhold_lines(out[k], rx)
    for k in _RUN_LIST_FIELDS:
        if isinstance(out.get(k), list):
            out[k] = [x for x in out[k] if not (isinstance(x, str) and rx.search(x))]
    return out

def _request_scope_llcs():
    """Effective project_co scope for this request (Phase 8).

    Full-access callers behave like Phase 7 (?portfolio= optional filter,
    absent = unfiltered → None). Everyone else is ALWAYS restricted to the
    portfolios where they hold one of the route's roles: a specific entitled
    ?portfolio= narrows to it (require_role already 403'd non-entitled
    requests); no param → the union. A role held GLOBALLY is that role on
    every portfolio. Returns None (no filter) or a set of llc names (possibly
    empty = no data).
    """
    pf = flask_request.args.get("portfolio")
    ent = _entitled_portfolios()
    if ent is None:
        return _portfolio_llcs(pf)
    if pf and pf != "all":
        return (_portfolio_llcs(pf) or set()) if pf in ent else set()
    return _llcs_of(ent)

def _caller_scope_llcs():
    """The caller's whole scope for this route, ignoring any ?portfolio=
    narrowing: None = everything, else a set of llc names. Use it for
    object-level checks ("may this caller touch THIS ticket?")."""
    ent = _entitled_portfolios()
    return None if ent is None else _llcs_of(ent)

def _scope_llcs_for_roles(roles):
    """The caller's scope for an ACTION that needs one of *roles* (admin on a
    portfolio can take any action there): None = everywhere, else llc names.
    Unlike the route-level helpers this is per ACTION, because one chat route
    serves actions with different role requirements."""
    if os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") == "0":
        return None
    if flask_session.get("api_key_auth"):
        ent = global_scope()
    elif not current_user.is_authenticated:
        return set()
    else:
        ent = portfolios_in_scope(current_user, tuple(roles) + ("admin",))
    return None if ent is None else _llcs_of(ent)

def _chat_scope_llcs():
    """Scope for orchestrator chat (DuckDB analyst + AE-Live): None = full
    access, else the union of the user's entitled portfolios' llc names."""
    return _caller_scope_llcs()

_OWNER_CACHE = {"ts": 0.0, "ok": False, "site": {}, "ae_site": {}, "storage": {},
                "llcs": set()}

def _owners():
    """Who owns what, from om_db (60s cache): site_id, AlsoEnergy site name
    and storage_id -> project_co, plus every registered project_co."""
    import time as _t
    if _t.time() - _OWNER_CACHE["ts"] > 60:
        try:
            with get_connection("om") as conn:
                sites = conn.execute(
                    "SELECT site_id, project_co FROM site_registry").fetchall()
                ae = conn.execute(
                    "SELECT DISTINCT ir.ae_site_name, s.project_co "
                    "FROM inverter_registry ir JOIN site_registry s "
                    "ON s.site_id = ir.site_id").fetchall()
                storage = conn.execute(
                    "SELECT storage_id, project_co FROM storage_registry").fetchall()
            _OWNER_CACHE.update(
                ts=_t.time(), ok=True,
                site={r["site_id"]: r["project_co"] for r in sites},
                ae_site={r["ae_site_name"]: r["project_co"] for r in ae},
                storage={r["storage_id"]: r["project_co"] for r in storage},
                llcs={r["project_co"] for r in sites})
        except Exception:
            # Keep whatever was loaded before. With nothing loaded, _is_unowned
            # treats every named owner as someone else's: unreadable is never
            # "nobody's".
            logger.exception("owner map load failed")
    return _OWNER_CACHE

def _is_unowned(project_co) -> bool:
    """No owner at all, or a name that is no registered entity (a bill
    addressed to a company we do not hold). Both are the home portfolio's.
    A name is only called unregistered when the registry could be read."""
    if not project_co:
        return True
    owners = _owners()
    return owners["ok"] and project_co not in owners["llcs"]

def _unowned_in_scope() -> bool:
    """A record no entity owns belongs to the HOME portfolio
    (core.portfolio.home_portfolio_id): visible to whoever may see that."""
    ent = _entitled_portfolios()
    pf = flask_request.args.get("portfolio")
    home = home_portfolio_id()
    narrowed_away = bool(pf) and pf != "all" and pf != home
    if ent is None:
        return not narrowed_away
    if home is None or home not in ent:
        return False
    return not narrowed_away

def _llc_visible(project_co) -> bool:
    """May the caller see a row owned by *project_co* in THIS request
    (?portfolio= narrowing included)? No owner, or a name that is no
    registered entity, is the home portfolio's."""
    llcs = _request_scope_llcs()
    if llcs is None:
        return True
    if _is_unowned(project_co):
        return _unowned_in_scope()
    return project_co in llcs

def _site_visible(site_id) -> bool:
    return _llc_visible(_owners()["site"].get(site_id) if site_id is not None else None)

def _ae_site_visible(ae_site_name) -> bool:
    return _llc_visible(_owners()["ae_site"].get(ae_site_name))

def _storage_visible(storage_id) -> bool:
    if _request_scope_llcs() is None:
        return True
    owner = _owners()["storage"].get(storage_id)
    return bool(owner) and _llc_visible(owner)

def _portfolio_visible(portfolio_id) -> bool:
    """May the caller see something made FOR a portfolio (a lender pack)?
    Anything not labelled with one portfolio (an all-portfolio pack) is for
    full-scope callers only."""
    ent = _entitled_portfolios()
    return ent is None or portfolio_id in ent

def _llc_in_scope(project_co) -> bool:
    """True when the caller may see or act on *project_co*, ignoring any
    ?portfolio= narrowing. A record with no owning entity belongs to the home
    portfolio."""
    llcs = _caller_scope_llcs()
    if llcs is None:
        return True
    if _is_unowned(project_co):
        ent = _entitled_portfolios()
        home = home_portfolio_id()
        return home is not None and home in (ent or set())
    return project_co in llcs

def _incident_llc(conn, incident_id):
    """project_co that owns an O&M ticket (om_db connection), or None."""
    row = conn.execute(
        "SELECT s.project_co FROM incident_tracker i "
        "LEFT JOIN site_registry s ON s.site_id = i.site_id "
        "WHERE i.incident_id = %s", (incident_id,)).fetchone()
    return row["project_co"] if row else None

def _incident_in_scope(conn, incident_id) -> bool:
    """May the caller see or act on this ticket? A ticket with no site is the
    home portfolio's."""
    if _caller_scope_llcs() is None:
        return True
    return _llc_in_scope(_incident_llc(conn, incident_id))

def _pf_filter(rows, key="project_co"):
    """Filter a list of dicts to the caller's effective portfolio scope. A row
    with no owner is the home portfolio's (_llc_visible)."""
    if _request_scope_llcs() is None:
        return rows
    return [r for r in rows if _llc_visible(r.get(key))]
