#!/usr/bin/env python3
"""sync_energy_sources.py — Upsert the monitoring equipment map from config.

Populates om_db's ``physical_sites`` and ``monitoring_sources`` from:

  * config/sites.json      — physical-site grain (Fairhaven = 4 rows), the seed
  * config/entities.json   — each entity's monitoring_provider = default
                             binding; storage.provider = BESS binding
  * config/energy-sources.json — credential refs, per-site timezones, and
                             EXTRA bindings (second feeds / overrides)

Config is the source of truth; the tables are the resolved view (the
``sync_portfolios.py`` pattern). Upserts only — never deletes: a binding
removed from config is a human decision to retire, not a sync side effect.

AlsoEnergy ``external_site_id`` is resolved from monitoring_system_name via
the AE site-name cache (``credentials/ae-sites-cache.json``) when available;
unresolved ids are stored NULL with a warning, never guessed.

Usage:
    python scripts/sync_energy_sources.py --dry-run   # print plan, write nothing
    python scripts/sync_energy_sources.py             # live upsert (om_db)
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DEFAULT_TZ = "America/Los_Angeles"


def load_configs():
    from core.config_loader import config_path
    with open(config_path("sites.json")) as f:
        sites = json.load(f).get("sites", [])
    with open(config_path("entities.json")) as f:
        entities = json.load(f).get("entities", [])
    es_path = config_path("energy-sources.json")
    energy = {}
    if os.path.exists(es_path):
        with open(es_path) as f:
            energy = json.load(f)
    return sites, entities, energy


def _ae_site_id_resolver():
    """monitoring_system_name -> AE numeric site id, via ae_lib's cache.

    Returns a callable; resolves to None (with the caller warning) when the
    cache is unavailable — an unknown external id is stored as NULL, never
    guessed from a name.
    """
    try:
        lib_dir = os.path.join(ROOT, "modules", "om-manager", "lib")
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)
        import ae_lib
        return ae_lib.match_site_name_to_id
    except Exception:
        return lambda _name: None


def build_plan(sites, entities, energy):
    """Pure: derive the physical-site rows and bindings to upsert."""
    ent_by_id = {e.get("id"): e for e in entities}
    cred_refs = (energy.get("defaults") or {}).get("credential_refs", {})
    tz_map = energy.get("site_timezones") or {}
    extra_bindings = [b for b in (energy.get("bindings") or [])
                      if b.get("provider") and b["provider"] != "CHANGE_ME"]

    phys_rows = []       # one per sites.json row
    bindings = []        # (site_config_id, provider, external_site_id|None,
                         #  credential_ref, priority, role)
    warnings = []

    # Entities with a storage block: BESS binding goes on the entity's site
    # only when the entity has exactly one physical site — guessing which of
    # several sites carries the battery is not a sync's call.
    sites_per_entity: dict[str, list[dict]] = {}
    for s in sites:
        sites_per_entity.setdefault(s.get("entity_id", ""), []).append(s)

    for s in sites:
        ent = ent_by_id.get(s.get("entity_id"))
        if not ent:
            warnings.append(f"site {s.get('id')}: unknown entity_id "
                            f"{s.get('entity_id')!r} — skipped")
            continue
        phys_rows.append({
            "site_config_id": s["id"],
            "project_co": ent["legal_name"],
            "name": s.get("display_name") or s["id"],
            "capacity_kw_dc": s.get("system_kw_dc"),
            "latitude": s.get("latitude"),
            "longitude": s.get("longitude"),
            "timezone": tz_map.get(s["id"]) or DEFAULT_TZ,
            "monitoring_system_name": s.get("monitoring_system_name"),
        })

        provider = (ent.get("monitoring_provider") or "alsoenergy").lower()
        if provider not in ("", "none"):
            bindings.append({
                "site_config_id": s["id"],
                "provider": provider,
                "external_site_id": None,   # filled below for AE
                "credential_ref": cred_refs.get(provider),
                "priority": 1,
                "role": "primary",
            })

        storage = ent.get("storage") or {}
        storage_provider = (storage.get("provider") or "").lower()
        if storage_provider:
            if len(sites_per_entity.get(ent["id"], [])) == 1:
                bindings.append({
                    "site_config_id": s["id"],
                    "provider": storage_provider,
                    "external_site_id": None,
                    "credential_ref": cred_refs.get(storage_provider),
                    "priority": 1,
                    "role": "primary",   # the primary BESS feed
                })
            else:
                warnings.append(
                    f"entity {ent['id']} has storage.provider="
                    f"{storage_provider!r} and multiple sites — add an "
                    f"explicit binding in energy-sources.json")

    for b in extra_bindings:
        provider = b["provider"].lower()
        ext_id = b.get("external_site_id") or None
        cred = b.get("credential_ref")
        if not cred and provider == "solaredge" and ext_id:
            # SolarEdge issues ONE KEY PER SITE — the ref is the env/secret
            # NAME carrying that site's key (resolver.provider_for).
            cred = f"SOLAREDGE_API_KEY_{ext_id}"
        bindings.append({
            "site_config_id": b["site"],
            "provider": provider,
            "external_site_id": ext_id,
            "credential_ref": cred or cred_refs.get(provider),
            "priority": int(b.get("priority", 2)),
            "role": b.get("role", "crosscheck"),
        })

    return phys_rows, bindings, warnings


def sync(dry_run: bool = False):
    sites, entities, energy = load_configs()
    phys_rows, bindings, warnings = build_plan(sites, entities, energy)

    # AE external ids from the site-name cache.
    resolve_ae = _ae_site_id_resolver()
    msn_by_site = {p["site_config_id"]: p.get("monitoring_system_name")
                   for p in phys_rows}
    for b in bindings:
        if b["provider"] == "alsoenergy" and not b["external_site_id"]:
            msn = msn_by_site.get(b["site_config_id"])
            ae_id = resolve_ae(msn) if msn else None
            if ae_id:
                b["external_site_id"] = str(ae_id)
            else:
                warnings.append(f"{b['site_config_id']}: AE site id "
                                f"unresolved for {msn!r} — stored NULL")

    for w in warnings:
        print(f"  WARNING: {w}")

    if dry_run:
        print(f"[DRY RUN] Would upsert {len(phys_rows)} physical_sites rows")
        for p in phys_rows:
            print(f"  {p['site_config_id']}: {p['project_co']} / {p['name']} "
                  f"tz={p['timezone']}")
        print(f"[DRY RUN] Would upsert {len(bindings)} monitoring_sources rows")
        for b in bindings:
            print(f"  {b['site_config_id']}: {b['provider']} prio={b['priority']} "
                  f"role={b['role']} ext={b['external_site_id']}")
        return

    from db.connection import get_connection
    conn = get_connection("om_db")
    try:
        with conn.cursor() as cur:
            # site_registry.site_id per project_co (legal entity)
            cur.execute("SELECT site_id, project_co FROM site_registry")
            reg = {r["project_co"]: r["site_id"] for r in cur.fetchall()}

            phys_ids: dict[str, int] = {}   # site_config_id -> physical_site_id
            n_phys = 0
            for p in phys_rows:
                entity_site_id = reg.get(p["project_co"])
                if entity_site_id is None:
                    print(f"  WARNING: {p['project_co']!r} not in site_registry "
                          f"— run sync_portfolios.py first; skipped "
                          f"{p['site_config_id']}")
                    continue
                cur.execute(
                    """
                    INSERT INTO physical_sites
                        (site_id, name, capacity_kw_dc, latitude, longitude, timezone)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (site_id, name) DO UPDATE SET
                        capacity_kw_dc = EXCLUDED.capacity_kw_dc,
                        latitude = EXCLUDED.latitude,
                        longitude = EXCLUDED.longitude,
                        timezone = EXCLUDED.timezone
                    RETURNING physical_site_id
                    """,
                    (entity_site_id, p["name"], p["capacity_kw_dc"],
                     p["latitude"], p["longitude"], p["timezone"]),
                )
                phys_ids[p["site_config_id"]] = cur.fetchone()["physical_site_id"]
                n_phys += 1
            print(f"Upserted {n_phys} physical_sites rows")

            n_bind = 0
            for b in bindings:
                phys_id = phys_ids.get(b["site_config_id"])
                if phys_id is None:
                    print(f"  WARNING: no physical site for binding "
                          f"{b['site_config_id']}/{b['provider']} — skipped")
                    continue
                # entity FK denormalized alongside the physical-site FK
                cur.execute(
                    "SELECT site_id FROM physical_sites WHERE physical_site_id = %s",
                    (phys_id,))
                entity_site_id = cur.fetchone()["site_id"]
                cur.execute(
                    """
                    INSERT INTO monitoring_sources
                        (site_id, physical_site_id, provider, external_site_id,
                         credential_ref, priority, role, active)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)
                    ON CONFLICT (physical_site_id, provider) DO UPDATE SET
                        external_site_id = EXCLUDED.external_site_id,
                        credential_ref = EXCLUDED.credential_ref,
                        priority = EXCLUDED.priority,
                        role = EXCLUDED.role
                    """,
                    (entity_site_id, phys_id, b["provider"],
                     b["external_site_id"], b["credential_ref"],
                     b["priority"], b["role"]),
                )
                n_bind += 1
            print(f"Upserted {n_bind} monitoring_sources rows")
        conn.commit()
    finally:
        conn.close()


def seed_devices(dry_run: bool = False):
    """Populate monitoring_devices from every binding via that binding's OWN
    driver (provider_for — per-site SolarEdge keys), matching inverters to
    inverter_registry through the one shared normalizer (core.inverter_names).

    Matching is deterministic and never fuzzy (the report_ticket_identity
    rule: the digit IS the device):

      * AlsoEnergy — existing path: site name via the AE site-name cache +
        normalized AE inverter name.
      * Other providers — the normalized device name must EXACTLY match a
        registry row for the entity's site (Meridian Health: AE "Inverter 3"
        == SolarEdge "Inverter 3"). AE's payload carries no serial (probed
        live 2026-08-13), so anything without an exact name match (e.g. Pine
        Hollow, where SolarEdge renumbered to "Inverter 11..28" vs AE
        "Inverter - 1.1 POI # 1") is stored with inverter_id NULL and a
        warning, never guessed."""
    from core.inverter_names import normalize_inverter_name
    from core.providers.monitoring.alsoenergy_client import _normalize_site_name
    from core.providers.monitoring.resolver import all_bindings, provider_for
    from db.connection import get_connection

    bindings = [b for b in all_bindings() if b.external_site_id]
    if not bindings:
        print("No bindings with external ids — run sync first")
        return

    conn = get_connection("om_db")
    drivers: set = set()
    try:
        with conn.cursor() as cur:
            # Entity (site_registry) site_id per physical site — the non-AE
            # name match is scoped to the entity's own registry rows.
            cur.execute("SELECT physical_site_id, site_id FROM physical_sites")
            site_id_by_phys = {r["physical_site_id"]: r["site_id"]
                               for r in cur.fetchall()}

            # Registry rows grouped by NORMALIZED site name (AE path) and by
            # entity site_id (non-AE path). Registry names come from the CF
            # Excel, AE names from the API; same site, drift in dashes/
            # whitespace — _normalize_site_name unifies the en-dash AE mixes
            # into the hyphen the registry stores.
            cur.execute("SELECT inverter_id, site_id, ae_site_name, "
                        "ae_inverter_name FROM inverter_registry")
            reg_by_site_name: dict[str, dict[str, int]] = {}
            reg_by_site_id: dict[int, dict[str, int]] = {}
            for r in cur.fetchall():
                site_key = _normalize_site_name(r["ae_site_name"] or "")
                norm = normalize_inverter_name(r["ae_inverter_name"])
                reg_by_site_name.setdefault(site_key, {})[norm] = r["inverter_id"]
                reg_by_site_id.setdefault(r["site_id"], {})[norm] = r["inverter_id"]

            n_up, n_matched, n_unmatched = 0, 0, 0
            for b in bindings:
                try:
                    driver = provider_for(b)
                except Exception as e:
                    print(f"  WARNING: {b.site_name}/{b.provider}: driver "
                          f"unavailable — {e}")
                    continue
                drivers.add(driver)
                try:
                    devices = driver.discover_devices(b.external_site_id)
                except Exception as e:
                    print(f"  WARNING: {b.site_name}/{b.provider}: discover "
                          f"failed — {e}")
                    continue

                if b.provider == "alsoenergy":
                    # AE's name for this site, for registry matching
                    ae_name = None
                    try:
                        from core.providers.monitoring import alsoenergy_client as _c
                        ae_name = _c.SITE_NAMES.get(int(b.external_site_id))
                    except Exception:
                        pass
                    site_reg = reg_by_site_name.get(
                        _normalize_site_name(ae_name or ""), {})
                else:
                    site_reg = reg_by_site_id.get(
                        site_id_by_phys.get(b.physical_site_id, 0), {})

                for d in devices:
                    inv_id = None
                    if d["device_type"] == "inverter":
                        inv_id = site_reg.get(normalize_inverter_name(d["name"]))
                        if inv_id is None:
                            n_unmatched += 1
                            print(f"  WARNING: {b.site_name}: {b.provider} "
                                  f"inverter {d['name']!r} has no exact "
                                  f"registry name match — stored with "
                                  f"inverter_id NULL")
                        else:
                            n_matched += 1
                    if dry_run:
                        n_up += 1
                        continue
                    cur.execute(
                        """
                        INSERT INTO monitoring_devices
                            (physical_site_id, inverter_id, provider,
                             external_site_id, external_device_id,
                             device_type, rated_kw, active)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)
                        ON CONFLICT (provider, external_device_id) DO UPDATE SET
                            physical_site_id = EXCLUDED.physical_site_id,
                            inverter_id = EXCLUDED.inverter_id,
                            device_type = EXCLUDED.device_type,
                            rated_kw = EXCLUDED.rated_kw
                        """,
                        (b.physical_site_id, inv_id, b.provider,
                         b.external_site_id, d["external_device_id"],
                         d["device_type"], d["rated_kw"]),
                    )
                    n_up += 1
        if not dry_run:
            conn.commit()
        prefix = "[DRY RUN] Would upsert" if dry_run else "Upserted"
        print(f"{prefix} {n_up} monitoring_devices rows "
              f"({n_matched} registry-matched, {n_unmatched} unmatched)")
    finally:
        for drv in drivers:
            try:
                drv.close()
            except Exception:
                pass
        conn.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--seed-devices", action="store_true",
                    help="also populate monitoring_devices for every binding "
                         "via its own driver (provider_for)")
    args = ap.parse_args()
    sync(dry_run=args.dry_run)
    if args.seed_devices:
        seed_devices(dry_run=args.dry_run)
