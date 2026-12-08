"""
Portfolio Resolution Utility
=============================
Maps project_co → portfolio via config (entities.json portfolio_id — the single
source of truth) with a database fallback (site_registry JOIN portfolios).

Used by agents and the dashboard to scope operations to a portfolio.
"""

from __future__ import annotations

import json
import structlog
from pathlib import Path
from functools import lru_cache

logger = structlog.get_logger(__name__)

from core.config_loader import config_path

_ROOT = Path(__file__).resolve().parents[1]
# Local-first: real tenant data lives in config/local/, the tracked copies are
# CHANGE_ME placeholders.
_PORTFOLIOS_JSON = config_path("portfolios.json")
_ENTITIES_JSON = config_path("entities.json")


@lru_cache(maxsize=4)
def _load_json(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        logger.warning("config file not found: %s", path)
        return {}


def get_portfolios() -> list[dict]:
    """All portfolios from config/portfolios.json (keys: id, legal_name, short_name, type, asset_class)."""
    return _load_json(str(_PORTFOLIOS_JSON)).get("portfolios", [])


def _entity_portfolio_map() -> dict[str, str]:
    """project_co (entity legal_name) → portfolio config id, from entities.json."""
    out = {}
    for e in _load_json(str(_ENTITIES_JSON)).get("entities", []):
        llc = e.get("legal_name")
        pid = e.get("portfolio_id")
        if llc and pid:
            out[llc] = pid
    return out


def resolve_portfolio(project_co: str) -> tuple[str | None, str | None]:
    """Resolve an project_co to its (portfolio config_id, portfolio legal_name).

    Config first (entities.json portfolio_id), then the database
    (site_registry JOIN portfolios). Returns (None, None) if not found.
    """
    pid = _entity_portfolio_map().get(project_co)
    if pid:
        for p in get_portfolios():
            if p.get("id") == pid:
                return pid, p.get("legal_name")
        return pid, None

    try:
        import sys
        if str(_ROOT) not in sys.path:
            sys.path.insert(0, str(_ROOT))
        from db.connection import get_connection

        with get_connection("om") as conn:
            row = conn.execute(
                "SELECT p.config_id, p.legal_name "
                "FROM site_registry sr JOIN portfolios p "
                "ON sr.portfolio_id = p.portfolio_id "
                "WHERE sr.project_co = %s LIMIT 1",
                (project_co,),
            ).fetchone()
            if row:
                return row["config_id"], row["legal_name"]
    except Exception as e:
        logger.debug("DB portfolio lookup failed: %s", e)

    logger.warning("No portfolio found for project_co=%s", project_co)
    return None, None


def llc_names_for_portfolio(config_id: str) -> list[str]:
    """All project_cos in a portfolio (by config id, e.g. 'port_1'). Config first, DB fallback."""
    members = [llc for llc, pid in _entity_portfolio_map().items() if pid == config_id]
    if members:
        return members

    try:
        import sys
        if str(_ROOT) not in sys.path:
            sys.path.insert(0, str(_ROOT))
        from db.connection import get_connection

        with get_connection("om") as conn:
            rows = conn.execute(
                "SELECT s.project_co FROM site_registry s "
                "JOIN portfolios p ON p.portfolio_id = s.portfolio_id "
                "WHERE p.config_id = %s",
                (config_id,),
            ).fetchall()
            return [r["project_co"] for r in rows]
    except Exception as e:
        logger.debug("DB project_cos lookup failed: %s", e)

    return []


def monitoring_provider(project_co: str) -> str:
    """The entity's monitoring provider ('alsoenergy' | 'enphase' | 'none'). Defaults to 'alsoenergy'."""
    for e in _load_json(str(_ENTITIES_JSON)).get("entities", []):
        if e.get("legal_name") == project_co:
            return e.get("monitoring_provider") or "alsoenergy"
    return "alsoenergy"


def is_alsoenergy_entity(project_co: str) -> bool:
    """True when the entity is monitored via AlsoEnergy (AE pipelines should skip others)."""
    return monitoring_provider(project_co) == "alsoenergy"


# ---------------------------------------------------------------------------
# Revenue model helpers — THE single source for ppa-vs-offset valuation.
# All downstream modules MUST use value_per_kwh(); duplicating the branch is
# a review failure (R7).
# ---------------------------------------------------------------------------

def _get_entity(project_co: str) -> dict:
    """Return the entity dict for *project_co* from config (or empty dict)."""
    for e in _load_json(str(_ENTITIES_JSON)).get("entities", []):
        if e.get("legal_name") == project_co:
            return e
    return {}


def revenue_model(project_co: str) -> str:
    """Return ``"ppa"`` or ``"offset"``.  Defaults to ``"ppa"`` when absent."""
    return _get_entity(project_co).get("revenue_model") or "ppa"


def is_offset_entity(project_co: str) -> bool:
    """True for owned-outright / power-offset entities (no PPA, no invoices)."""
    return revenue_model(project_co) == "offset"


def value_per_kwh(project_co: str) -> float | None:
    """THE single valuation rule for an entity.

    * **PPA entities** → ``ppa_rate_per_kwh`` from config (or the latest
      ``om.ppa_rate_schedule`` row when available).
    * **Offset entities** → ``offset_value_per_kwh`` from config (may be
      ``None`` — the avoided retail rate has not been set yet).

    Returns ``None`` when the rate is genuinely unknown (offset with no
    ``offset_value_per_kwh``, or entity not found).  Callers MUST handle
    ``None`` — never substitute 0.
    """
    ent = _get_entity(project_co)
    if not ent:
        return None

    model = ent.get("revenue_model") or "ppa"

    if model == "offset":
        val = ent.get("offset_value_per_kwh")
        return float(val) if val is not None else None

    # PPA — try DB rate schedule first, fall back to config field
    cfg_rate = ent.get("ppa_rate_per_kwh")
    if cfg_rate and float(cfg_rate) > 0:
        return float(cfg_rate)

    try:
        import sys as _sys
        if str(_ROOT) not in _sys.path:
            _sys.path.insert(0, str(_ROOT))
        from db.connection import get_connection  # type: ignore[import-untyped]

        with get_connection("om") as conn:
            row = conn.execute(
                "SELECT base_rate_per_kwh FROM ppa_rate_schedule "
                "WHERE project_co = %s ORDER BY effective_date DESC LIMIT 1",
                (project_co,),
            ).fetchone()
            if row and row["base_rate_per_kwh"]:
                return float(row["base_rate_per_kwh"])
    except Exception:
        logger.debug("ppa_rate_schedule lookup failed for %s", project_co)

    return None
