#!/usr/bin/env python3
"""seed_portfolio_roles.py — Phase 8 cutover seeding.

For every existing user with global NON-admin roles, copy each of those roles
onto EVERY portfolio in config/portfolios.json, so behavior is unchanged at
cutover (admins then prune per portfolio). Platform admins (global 'admin')
are skipped — they see everything by definition.

Idempotent: uses ON CONFLICT DO NOTHING.

Usage:
    python3 scripts/seed_portfolio_roles.py [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def seed(dry_run: bool = False) -> None:
    from db.connection import get_connection

    from core.config_loader import config_path
    with open(config_path("portfolios.json")) as f:
        portfolio_ids = [p["id"] for p in json.load(f).get("portfolios", [])]

    with get_connection("office_manager") as conn:
        rows = conn.execute(
            "SELECT u.id, u.email, r.name AS role "
            "FROM dashboard_users u "
            "JOIN dashboard_user_roles ur ON ur.user_id = u.id "
            "JOIN dashboard_roles r ON r.id = ur.role_id "
            "WHERE r.name != 'admin' ORDER BY u.id"
        ).fetchall()

        plan = [(r["id"], r["email"], r["role"], pf)
                for r in rows for pf in portfolio_ids]
        for uid, email, role, pf in plan:
            print(f"  {'[DRY] ' if dry_run else ''}{email}: {role} @ {pf}")
        if dry_run:
            print(f"[DRY RUN] would insert {len(plan)} grants")
            return
        n = 0
        for uid, _email, role, pf in plan:
            conn.execute(
                "INSERT INTO user_portfolio_roles "
                "(user_id, portfolio_config_id, role_name, granted_by) "
                "VALUES (%s, %s, %s, 'seed_phase8') "
                "ON CONFLICT DO NOTHING",
                (uid, pf, role),
            )
            n += 1
        print(f"Seeded {n} portfolio-role grants across {len(portfolio_ids)} portfolios")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    seed(dry_run=parser.parse_args().dry_run)
