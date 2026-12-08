#!/usr/bin/env python3
"""sync_portfolios.py — Upsert portfolios + site_registry.portfolio_id from config JSON.

Usage:
    python scripts/sync_portfolios.py          # reads config/portfolios.json + config/entities.json
    python scripts/sync_portfolios.py --dry-run

Requires: DB_HOST set (PostgreSQL). Operates on om_db only.
"""
from __future__ import annotations
import argparse
import json
import os
import sys

# Add project root to path
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _get_conn():
    from db.connection import get_connection
    return get_connection("om_db")


def load_config():
    # config_path resolves config/local/ first. Joining ROOT/"config" directly
    # reads the tracked CHANGE_ME template with no error, so the sync silently
    # upserts placeholder rows (and no storage assets at all).
    from core.config_loader import config_path
    portfolios_path = config_path("portfolios.json")
    entities_path = config_path("entities.json")
    with open(portfolios_path) as f:
        portfolios = json.load(f).get("portfolios", [])
    with open(entities_path) as f:
        entities = json.load(f).get("entities", [])
    return portfolios, entities


def sync(dry_run: bool = False):
    portfolios, entities = load_config()

    # Build entity_id -> portfolio_id mapping
    entity_portfolio = {}
    for e in entities:
        eid = e.get("id", "")
        pid = e.get("portfolio_id", "")
        if eid and pid:
            entity_portfolio[e.get("legal_name", "")] = pid

    if dry_run:
        print(f"[DRY RUN] Would upsert {len(portfolios)} portfolios")
        print(f"[DRY RUN] Would update {len(entity_portfolio)} site_registry rows")
        return

    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # Upsert portfolios
            for p in portfolios:
                cur.execute(
                    """
                    INSERT INTO portfolios (config_id, legal_name, short_name, type, asset_class)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (config_id) DO UPDATE SET
                        legal_name = EXCLUDED.legal_name,
                        short_name = EXCLUDED.short_name,
                        type = EXCLUDED.type,
                        asset_class = EXCLUDED.asset_class
                    """,
                    (p["id"], p["legal_name"], p.get("short_name"), p.get("type", "holding_company"), p.get("asset_class")),
                )
            print(f"Upserted {len(portfolios)} portfolios")

            # Build config_id -> portfolio_id (serial PK) lookup
            cur.execute("SELECT portfolio_id, config_id FROM portfolios")
            pid_map = {row["config_id"]: row["portfolio_id"] for row in cur.fetchall()}

            # Insert site_registry rows missing for configured entities (e.g. R1001),
            # then map every entity row to its portfolio.
            ent_by_llc = {e.get("legal_name"): e for e in entities if e.get("legal_name")}
            inserted = 0
            updated = 0
            for project_co, config_id in entity_portfolio.items():
                pg_pid = pid_map.get(config_id)
                if pg_pid is None:
                    print(f"  WARNING: config_id '{config_id}' not found in portfolios table")
                    continue
                # Look up the entity ONCE, before branching. Reading it only in
                # the insert branch let `e` leak from the enclosing loop, so every
                # UPDATE wrote the LAST entity's type — all nine rows came out
                # "residential_portfolio".
                e = ent_by_llc.get(project_co, {})
                cur.execute("SELECT 1 FROM site_registry WHERE project_co = %s", (project_co,))
                if cur.fetchone() is None:
                    cur.execute(
                        "INSERT INTO site_registry "
                        "(project_co, short_name, region, system_kw_dc, ppa_rate_per_kwh, "
                        "portfolio_id, entity_type) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        (project_co, e.get("short_name"), e.get("region"),
                         e.get("system_kw_dc") or 0, e.get("ppa_rate_per_kwh") or 0, pg_pid,
                         e.get("type") or "spv"),
                    )
                    inserted += 1
                else:
                    # entity_type mirrors entities.json `type`. It is what makes
                    # "the project company LLCs" answerable in SQL: not every
                    # entity is an SPV (R1001 is a cash-purchase residential
                    # portfolio — no debt, no PPA), and without the distinction
                    # a 9-row answer to an 8-LLC question dropped a real LLC.
                    cur.execute(
                        "UPDATE site_registry SET portfolio_id = %s, entity_type = %s "
                        "WHERE project_co = %s",
                        (pg_pid, e.get("type") or "spv", project_co),
                    )
                    updated += cur.rowcount
            print(f"Inserted {inserted} missing site_registry rows, updated {updated} "
                  f"with portfolio_id + entity_type")

            # ── Upsert storage_registry from storage blocks ──────────
            storage_upserted = 0
            for e in entities:
                storage_cfg = e.get("storage")
                if not storage_cfg:
                    continue
                llc = e.get("legal_name", "")
                cur.execute("SELECT site_id FROM site_registry WHERE project_co = %s", (llc,))
                row = cur.fetchone()
                if not row:
                    print(f"  WARNING: no site_registry row for '{llc}', skipping storage")
                    continue
                site_id = row["site_id"]
                for asset in storage_cfg.get("assets", []):
                    model = asset.get("model", "")
                    cur.execute(
                        "SELECT storage_id FROM storage_registry WHERE project_co = %s AND model = %s",
                        (llc, model),
                    )
                    existing = cur.fetchone()
                    if existing:
                        cur.execute(
                            """UPDATE storage_registry SET
                                nameplate_kw = %s, nameplate_kwh = %s, chemistry = %s,
                                oem = %s, warranty_soh_floor_pct = %s, updated_at = NOW()
                               WHERE storage_id = %s""",
                            (asset.get("nameplate_kw", 0), asset.get("nameplate_kwh", 0),
                             asset.get("chemistry"), asset.get("oem"),
                             asset.get("warranty_soh_floor_pct", 80), existing["storage_id"]),
                        )
                    else:
                        cur.execute(
                            """INSERT INTO storage_registry
                                (site_id, project_co, nameplate_kw, nameplate_kwh, chemistry,
                                 oem, model, install_date, warranty_end,
                                 warranty_soh_floor_pct, status)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active')""",
                            (site_id, llc, asset.get("nameplate_kw", 0),
                             asset.get("nameplate_kwh", 0), asset.get("chemistry"),
                             asset.get("oem"), model, asset.get("install_date"),
                             asset.get("warranty_end"),
                             asset.get("warranty_soh_floor_pct", 80)),
                        )
                    storage_upserted += 1
            print(f"Upserted {storage_upserted} storage_registry rows")

        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync portfolios from config to DB")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    sync(dry_run=args.dry_run)