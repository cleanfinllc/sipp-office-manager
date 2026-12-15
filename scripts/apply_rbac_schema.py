#!/usr/bin/env python3
"""
Apply RBAC schema to office_manager_db.

Handles migration from the old single-column schema (role TEXT) to the new
3-table design (dashboard_roles, dashboard_users, dashboard_user_roles).

Usage:
    python scripts/apply_rbac_schema.py
    DASHBOARD_ADMIN_EMAIL=admin@yourdomain.com python scripts/apply_rbac_schema.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db.connection import get_connection

def _old_schema_present(conn) -> bool:
    """Return True if the old single-column dashboard_users table exists."""
    row = conn.execute("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'dashboard_users' AND column_name = 'role'
        LIMIT 1
    """).fetchone()
    return row is not None

def _drop_old_table(conn):
    print("[apply_rbac_schema] Dropping old dashboard_users (single-column schema)...")
    conn.execute("DROP TABLE IF EXISTS dashboard_users CASCADE")

def main():
    admin_email = os.environ.get("DASHBOARD_ADMIN_EMAIL", "").strip()
    if not admin_email:
        print("[apply_rbac_schema] DASHBOARD_ADMIN_EMAIL not set — skipping bootstrap admin seed.")
        print("                    Set DASHBOARD_ADMIN_EMAIL to auto-create the first admin user.")

    with get_connection("office_manager") as conn:
        if _old_schema_present(conn):
            _drop_old_table(conn)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_roles (
                id          SERIAL PRIMARY KEY,
                name        TEXT NOT NULL UNIQUE,
                description TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_users (
                id            SERIAL PRIMARY KEY,
                email         TEXT NOT NULL UNIQUE,
                display_name  TEXT,
                google_id     TEXT UNIQUE,
                is_active     BOOLEAN NOT NULL DEFAULT FALSE,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_login_at TIMESTAMPTZ
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_user_roles (
                user_id    INTEGER NOT NULL REFERENCES dashboard_users(id) ON DELETE CASCADE,
                role_id    INTEGER NOT NULL REFERENCES dashboard_roles(id) ON DELETE CASCADE,
                granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                granted_by TEXT,
                PRIMARY KEY (user_id, role_id)
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_dashboard_users_email
                ON dashboard_users(email)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_dashboard_users_google
                ON dashboard_users(google_id)
        """)

        conn.execute("""
            INSERT INTO dashboard_roles (name, description) VALUES
                ('admin',     'Full access to all tabs and actions'),
                ('finance',   'AR Tools, Cash Mgmt, AP Tools, Entity Calendar'),
                ('field_ops', 'O&M Console (dispatch), Inverter Matrix'),
                ('analyst',   'Read-only: Overview, AR, Cash, Inverters, Calendar')
            ON CONFLICT (name) DO NOTHING
        """)

        # ── Audit log table ──
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rbac_audit_log (
                id           SERIAL PRIMARY KEY,
                action       TEXT        NOT NULL,
                actor        TEXT,
                target_user  TEXT,
                detail       TEXT,
                ip_address   TEXT,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_audit_action
                ON rbac_audit_log(action)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_audit_actor
                ON rbac_audit_log(actor)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_audit_created_at
                ON rbac_audit_log(created_at)
        """)

        print("[apply_rbac_schema] RBAC schema ready (3 tables + audit log + 4 roles seeded).")

        if admin_email:
            existing = conn.execute(
                "SELECT id, is_active FROM dashboard_users WHERE email = %s",
                (admin_email,),
            ).fetchone()

            if existing:
                if not existing["is_active"]:
                    conn.execute(
                        "UPDATE dashboard_users SET is_active = TRUE WHERE id = %s",
                        (existing["id"],),
                    )
                    print(f"[apply_rbac_schema] Activated existing user: {admin_email}")

                role_row = conn.execute(
                    "SELECT id FROM dashboard_roles WHERE name = 'admin'"
                ).fetchone()
                conn.execute("""
                    INSERT INTO dashboard_user_roles (user_id, role_id, granted_by)
                    VALUES (%s, %s, 'bootstrap')
                    ON CONFLICT DO NOTHING
                """, (existing["id"], role_row["id"]))
                print(f"[apply_rbac_schema] Admin role ensured for: {admin_email}")
            else:
                cur = conn.execute(
                    "INSERT INTO dashboard_users (email, is_active) VALUES (%s, TRUE) RETURNING id",
                    (admin_email,),
                )
                new_id = cur.fetchone()["id"]
                role_row = conn.execute(
                    "SELECT id FROM dashboard_roles WHERE name = 'admin'"
                ).fetchone()
                conn.execute(
                    "INSERT INTO dashboard_user_roles (user_id, role_id, granted_by) "
                    "VALUES (%s, %s, 'bootstrap')",
                    (new_id, role_row["id"]),
                )
                print(f"[apply_rbac_schema] Bootstrap admin created: {admin_email}")

if __name__ == "__main__":
    main()
