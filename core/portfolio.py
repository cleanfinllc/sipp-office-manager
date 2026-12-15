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


def _portfolio_config() -> dict:
    """portfolios.json as resolved (config/local first). The one read every
    function below goes through, so a test can pin the access settings."""
    return _load_json(str(_PORTFOLIOS_JSON))


def get_portfolios() -> list[dict]:
    """All portfolios from config/portfolios.json (keys: id, legal_name, short_name, type, asset_class)."""
    return _portfolio_config().get("portfolios", [])


#: portfolios.json ``access`` value for a portfolio that only people granted a
#: role ON IT may see. A global role, a platform admin and the API key do not
#: reach it. Anything else (or no key) is an ordinary portfolio.
ACCESS_RESTRICTED = "restricted"


def all_portfolio_ids() -> set[str]:
    return {p["id"] for p in get_portfolios() if p.get("id")}


def restricted_portfolio_ids() -> set[str]:
    """Portfolios that need an explicit per-portfolio grant (see ACCESS_RESTRICTED)."""
    return {p["id"] for p in get_portfolios()
            if p.get("id") and p.get("access") == ACCESS_RESTRICTED}


def home_portfolio_id() -> str | None:
    """The portfolio that owns whatever no entity owns.

    The deployment's own channels (its mailbox, books, vendor directory) and
    any record that names no entity belong to one portfolio: portfolios.json
    ``home_portfolio``, else the only unrestricted portfolio. With several
    unrestricted portfolios and no setting there is no home, and an unowned
    record is visible to full-scope callers only.
    """
    configured = _portfolio_config().get("home_portfolio")
    if configured:
        return configured
    open_ids = all_portfolio_ids() - restricted_portfolio_ids()
    return next(iter(open_ids)) if len(open_ids) == 1 else None


def restricted_llcs() -> set[str]:
    """Entities of restricted portfolios: what a tenant-wide report, email or
    prompt must leave out, because its audience is not limited to the people
    granted that portfolio."""
    restricted = restricted_portfolio_ids()
    if not restricted:
        return set()
    return {llc for llc, pid in _entity_portfolio_map().items() if pid in restricted}


class LlcScope(frozenset):
    """The entities a caller may see or act on (their legal names).

    Code that only asks ``name in scope`` can treat it as a plain set. Two
    extra facts let a caller who has EVERYTHING EXCEPT a restricted portfolio
    keep the deployment's shared records, which a plain include-set would
    take away:

    ``unowned``   the caller's portfolios include the home portfolio, so a
                  record no entity owns (the shared mailbox, a bill naming no
                  LLC, a run log) is theirs.
    ``excluded``  the entities left out. With ``unowned`` set, the scope reads
                  as "everything except these".
    """

    def __new__(cls, llcs=(), *, unowned: bool = False, excluded=()):
        self = super().__new__(cls, llcs)
        self.unowned = bool(unowned)
        self.excluded = frozenset(excluded)
        return self

    def allows(self, name) -> bool:
        if name in self:
            return True
        return self.unowned and name not in self.excluded


def scope_allows(scope, name) -> bool:
    """Is a record owned by *name* inside *scope*? ``None`` scope = everything.
    A blank or unregistered owner is the home portfolio's (LlcScope.unowned)."""
    if scope is None:
        return True
    if isinstance(scope, LlcScope):
        return scope.allows(name or "")
    return (name or "") in scope


def is_complement_scope(scope) -> bool:
    """True for "everything except the excluded entities": the caller holds
    the home portfolio, so shared channels and ownerless records are theirs."""
    return isinstance(scope, LlcScope) and scope.unowned


def scope_for_portfolios(portfolio_ids) -> LlcScope:
    """The LlcScope of a set of portfolio config ids."""
    ids = set(portfolio_ids or ())
    emap = _entity_portfolio_map()
    llcs = {llc for llc, pid in emap.items() if pid in ids}
    return LlcScope(llcs, unowned=home_portfolio_id() in ids,
                    excluded=restricted_llcs() - llcs)


def entity_names(llcs) -> set[str]:
    """Every name the given entities go by: legal, short, invoice aliases."""
    llcs = set(llcs or ())
    names = set(llcs)
    for e in _load_json(str(_ENTITIES_JSON)).get("entities", []):
        if e.get("legal_name") in llcs:
            names |= {n for n in [e.get("short_name"),
                                  *(e.get("invoice_name_aliases") or [])] if n}
    return names


def identifying_terms(llcs) -> set[str]:
    """Text that identifies the given entities in free text (a run log, a mail
    subject): their names and aliases, their sites, their storage assets,
    their portfolio's names when every member is in *llcs*, and any monitoring
    or storage provider that ONLY they use. Terms under four characters are
    left out: they would match everything."""
    llcs = set(llcs or ())
    if not llcs:
        return set()
    terms = entity_names(llcs)
    entities = _load_json(str(_ENTITIES_JSON)).get("entities", [])
    ids, ours, theirs = set(), set(), set()
    for e in entities:
        providers = {e.get("monitoring_provider"),
                     (e.get("storage") or {}).get("provider")} - {None, ""}
        if e.get("legal_name") in llcs:
            ids.add(e.get("id"))
            ours |= providers
            terms.add(e.get("filename_token") or "")
            for a in (e.get("storage") or {}).get("assets") or []:
                terms.add(a.get("name") or "")
        else:
            theirs |= providers
    terms |= ours - theirs
    try:
        sites = _load_json(str(config_path("sites.json"))).get("sites", [])
    except Exception:
        sites = []
    for s in sites:
        if s.get("entity_id") in ids:
            terms |= {s.get("display_name") or "", s.get("monitoring_system_name") or ""}
    emap = _entity_portfolio_map()
    for p in get_portfolios():
        members = {llc for llc, pid in emap.items() if pid == p.get("id")}
        if members and members <= llcs:
            terms |= {p.get("legal_name") or "", p.get("short_name") or ""}
    return {t.strip() for t in terms if t and len(t.strip()) >= 4}


def text_matcher(terms):
    """Compiled case-insensitive matcher for *terms* (whitespace-tolerant), or
    None when there is nothing to match."""
    import re
    parts = [r"\s+".join(re.escape(w) for w in t.split())
             for t in sorted(terms or (), key=len, reverse=True) if t.strip()]
    return re.compile("|".join(parts), re.IGNORECASE) if parts else None


def withhold_lines(text, matcher, note="restricted portfolio"):
    """*text* without the lines *matcher* hits, and a closing count of what
    was withheld. A name-based screen, not a guarantee: a line that describes
    the entity without naming it stays."""
    if not text or matcher is None or not isinstance(text, str):
        return text
    kept, dropped = [], 0
    for line in text.splitlines():
        if matcher.search(line):
            dropped += 1
        else:
            kept.append(line)
    if not dropped:
        return text
    kept.append(f"[{dropped} line(s) withheld: {note}]")
    return "\n".join(kept)


def for_shared_audience(rows, key: str = "project_co") -> list:
    """*rows* without those owned by a restricted portfolio's entity.

    For anything whose audience is the deployment's shared recipients (a
    tenant-wide report or status email): a restricted portfolio is seen only
    by the people granted it, and a shared group is not that list."""
    hidden = restricted_llcs()
    rows = list(rows)
    if not hidden:
        return rows
    return [r for r in rows if r[key] not in hidden]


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
