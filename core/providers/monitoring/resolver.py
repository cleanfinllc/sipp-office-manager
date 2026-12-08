"""Equipment-map resolver — which platform serves which physical site.

Reads om_db's ``physical_sites`` + ``monitoring_sources`` (populated from
config by ``scripts/sync_energy_sources.py``) and answers, per physical
site, the ordered list of feed bindings: priority 1 is the primary feed,
higher priorities are fallbacks/cross-checks.

Data-only: this module never instantiates a driver. ``EnergyDataService``
(the facade) turns a binding into a live provider via the factory + secrets;
keeping resolution separate means consumers can ask "who serves this site?"
without touching credentials.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class SiteBinding:
    """One (physical site, provider) feed binding, priority-ordered."""
    physical_site_id: int
    site_name: str
    project_co: str            # legal entity
    provider: str
    external_site_id: Optional[str]
    credential_ref: Optional[str]
    priority: int
    role: str                  # primary | crosscheck
    active: bool
    timezone: Optional[str]


_BINDING_SQL = """
    SELECT ms.physical_site_id, ps.name AS site_name, sr.project_co,
           ms.provider, ms.external_site_id, ms.credential_ref,
           ms.priority, ms.role, ms.active, ps.timezone
    FROM monitoring_sources ms
    JOIN physical_sites ps ON ps.physical_site_id = ms.physical_site_id
    JOIN site_registry sr ON sr.site_id = ps.site_id
"""


def _rows_to_bindings(rows) -> list[SiteBinding]:
    return [SiteBinding(
        physical_site_id=r["physical_site_id"],
        site_name=r["site_name"],
        project_co=r["project_co"],
        provider=r["provider"],
        external_site_id=r["external_site_id"],
        credential_ref=r["credential_ref"],
        priority=r["priority"],
        role=r["role"],
        active=bool(r["active"]),
        timezone=r["timezone"],
    ) for r in rows]


def _query(where: str, params: tuple, active_only: bool = True) -> list[SiteBinding]:
    from db.connection import get_connection
    clauses = [where] if where else []
    if active_only:
        clauses.append("ms.active")
    sql = _BINDING_SQL
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ms.physical_site_id, ms.priority, ms.provider"
    conn = get_connection("om_db")
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return _rows_to_bindings(cur.fetchall())
    finally:
        conn.close()


def bindings_for_site(physical_site_id: int, active_only: bool = True) -> list[SiteBinding]:
    """Ordered feed bindings for one physical site (priority 1 first)."""
    return _query("ms.physical_site_id = %s", (physical_site_id,), active_only)


def bindings_for_site_name(name: str, active_only: bool = True) -> list[SiteBinding]:
    """Ordered feed bindings for a physical site by its display name."""
    return _query("ps.name = %s", (name,), active_only)


def bindings_for_entity(project_co: str, active_only: bool = True) -> list[SiteBinding]:
    """All bindings across a legal entity's physical sites."""
    return _query("sr.project_co = %s", (project_co,), active_only)


def bindings_for_provider(provider: str, active_only: bool = True) -> list[SiteBinding]:
    """Every site a given platform serves — a driver's work list."""
    return _query("ms.provider = %s", (provider.lower(),), active_only)


def all_bindings(active_only: bool = True) -> list[SiteBinding]:
    """The whole equipment map."""
    return _query("", (), active_only)


def primary_binding(physical_site_id: int) -> Optional[SiteBinding]:
    """The priority-1 feed for a site, or None if the site is unbound."""
    bindings = bindings_for_site(physical_site_id)
    return bindings[0] if bindings else None


# ── Binding-scoped provider construction ────────────────────────────────────
# SolarEdge issues ONE API KEY PER SITE, so a provider instance must be built
# with the BINDING's credentials, not a process-wide env singleton. Keys are
# looked up FIRST in config/local/energy-sources.json -> solaredge_api_keys
# (gitignored tenant config, keyed by external_site_id), then through the
# secrets provider via the binding's credential_ref / conventional
# SOLAREDGE_API_KEY_<siteId> env-var name, so the same ref works locally
# (env) and in cloud (Secret Manager / Key Vault).

_PROVIDER_CACHE: dict = {}


class CredentialUnresolved(RuntimeError):
    """A binding names a credential nothing can serve — a named failure,
    never a silent empty-credential adapter."""

    def __init__(self, binding: "SiteBinding"):
        self.binding = binding
        super().__init__(
            f"credential_ref {binding.credential_ref!r} for "
            f"{binding.provider}/{binding.site_name} resolves to nothing — "
            f"set the key in config/local/energy-sources.json -> "
            f"solaredge_api_keys or the env var / secret of that name")


def _config_key_for(external_site_id: str) -> str:
    """Per-site key from config/local/energy-sources.json -> solaredge_api_keys
    (the gitignored tenant config). Read via config_path so the local copy
    wins over the tracked template; missing/absent -> \"\"."""
    try:
        from core.config_loader import config_path
        import json
        with open(config_path("energy-sources.json")) as f:
            cfg = json.load(f)
        return str((cfg.get("solaredge_api_keys") or {}).get(external_site_id) or "")
    except Exception:
        return ""


def _solaredge_key_for(binding: "SiteBinding") -> str:
    """Per-site key lookup order: the equipment-map config file
    (solaredge_api_keys keyed by external_site_id), then the binding's
    credential_ref, then the conventional SOLAREDGE_API_KEY_<external_site_id>
    name, then the legacy account-wide SOLAREDGE_API_KEY (kept for single-key
    dev setups)."""
    if binding.external_site_id:
        from_config = _config_key_for(binding.external_site_id)
        if from_config:
            return from_config
    from core.providers.secrets.factory import get_secrets_provider
    secrets = get_secrets_provider()
    candidates = [binding.credential_ref or ""]
    if binding.external_site_id:
        candidates.append(f"SOLAREDGE_API_KEY_{binding.external_site_id}")
    candidates.append("SOLAREDGE_API_KEY")
    for ref in candidates:
        if not ref or "/" in ref:      # "solaredge/main"-style legacy refs
            continue                   # are not env/secret names — skip
        value = secrets.get_optional(ref)
        if value:
            return value
    return ""


def provider_for(binding: "SiteBinding"):
    """Instantiate the binding's driver with the binding's OWN credentials.

    Cached per (provider, credential key) so two sites sharing a key share
    an adapter while two sites with distinct keys get distinct adapters.
    AlsoEnergy ignores per-binding credentials — the token broker owns its
    auth. Raises CredentialUnresolved when a per-site credential is
    required and nothing resolves.
    """
    from core.providers.monitoring.factory import get_monitoring_provider

    if binding.provider == "solaredge":
        api_key = _solaredge_key_for(binding)
        if not api_key:
            raise CredentialUnresolved(binding)
        cache_key = ("solaredge", api_key)
        if cache_key not in _PROVIDER_CACHE:
            _PROVIDER_CACHE[cache_key] = get_monitoring_provider(
                "solaredge", api_key=api_key)
        return _PROVIDER_CACHE[cache_key]

    # sma / enphase / tesla / alsoenergy: account-scoped credentials —
    # from_env()/broker paths are correct until a per-site scheme is proven
    # real for them (SMA granularity TBD when credentials arrive).
    cache_key = (binding.provider, "")
    if cache_key not in _PROVIDER_CACHE:
        _PROVIDER_CACHE[cache_key] = get_monitoring_provider(binding.provider)
    return _PROVIDER_CACHE[cache_key]
