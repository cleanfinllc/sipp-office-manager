"""Portfolio-scope helpers — extracted from dashboard/app.py (Phase 8 RBAC).

Deny-by-default row scoping shared by every blueprint. No dependency on the Flask
app object, so it imports cleanly ahead of dashboard.app.
"""
import os
import structlog
from db.connection import get_connection
from flask import request as flask_request, session as flask_session
from flask_login import current_user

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

def _has_full_data_access() -> bool:
    """True for auth-off local dev, API-key sessions, and platform admins."""
    if os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") == "0":
        return True
    if flask_session.get("api_key_auth"):
        return True
    return current_user.is_authenticated and getattr(current_user, "is_platform_admin", False)

def _request_scope_llcs():
    """Effective project_co scope for this request (Phase 8).

    Full-access callers behave like Phase 7 (?portfolio= optional filter,
    absent = unfiltered → None). Portfolio-scoped users are ALWAYS restricted:
    a specific entitled ?portfolio= narrows to it (require_role already 403'd
    non-entitled requests); no param → union of their entitled portfolios.
    Returns None (no filter) or a set of llc names (possibly empty = no data).
    """
    pf = flask_request.args.get("portfolio")
    if _has_full_data_access():
        return _portfolio_llcs(pf)
    if not current_user.is_authenticated:
        return set()
    ent = current_user.entitled_portfolios()  # set (never None here)
    if pf and pf != "all":
        return _portfolio_llcs(pf) if pf in (ent or set()) else set()
    out: set = set()
    for p in (ent or set()):
        s = _portfolio_llcs(p)
        if s:
            out |= s
    return out

def _chat_scope_llcs():
    """Scope for orchestrator chat (DuckDB analyst + AE-Live): None = full
    access, else the union of the user's entitled portfolios' llc names."""
    if _has_full_data_access():
        return None
    if not current_user.is_authenticated:
        return set()
    out: set = set()
    for p in (current_user.entitled_portfolios() or set()):
        s = _portfolio_llcs(p)
        if s:
            out |= s
    return out

def _pf_filter(rows, key="project_co"):
    """Filter a list of dicts to the caller's effective portfolio scope."""
    llcs = _request_scope_llcs()
    if llcs is None:
        return rows
    return [r for r in rows if r.get(key) in llcs]
