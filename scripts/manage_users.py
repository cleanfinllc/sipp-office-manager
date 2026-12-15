#!/usr/bin/env python3
"""
CLI tool to manage dashboard RBAC users.

Usage:
    python scripts/manage_users.py list
    python scripts/manage_users.py assign admin@yourdomain.com admin
    python scripts/manage_users.py assign admin@yourdomain.com finance analyst
    python scripts/manage_users.py revoke admin@yourdomain.com finance
    python scripts/manage_users.py deactivate admin@yourdomain.com
    python scripts/manage_users.py activate admin@yourdomain.com
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db.connection import get_connection

VALID_ROLES = ("admin", "finance", "field_ops", "analyst")

def _get_user(conn, email: str):
    return conn.execute(
        "SELECT id, email, display_name, is_active FROM dashboard_users WHERE email = %s",
        (email,),
    ).fetchone()

def _get_user_roles(conn, user_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT r.name FROM dashboard_roles r "
        "JOIN dashboard_user_roles ur ON ur.role_id = r.id "
        "WHERE ur.user_id = %s ORDER BY r.name",
        (user_id,),
    ).fetchall()
    return [r["name"] for r in rows]

def cmd_list(args):
    with get_connection("office_manager") as conn:
        rows = conn.execute(
            "SELECT id, email, display_name, is_active, last_login_at "
            "FROM dashboard_users ORDER BY id"
        ).fetchall()
        if not rows:
            print("No dashboard users found.")
            return
        print(f"{'ID':<5} {'Email':<40} {'Name':<20} {'Roles':<30} {'Active':<7} {'Last Login'}")
        print("-" * 125)
        for r in rows:
            roles = _get_user_roles(conn, r["id"])
            print(
                f"{r['id']:<5} {r['email']:<40} {(r.get('display_name') or ''):<20} "
                f"{','.join(roles) or '(none)':<30} {r['is_active']!s:<7} "
                f"{str(r.get('last_login_at') or '-')[:19]}"
            )

def cmd_assign(args):
    roles = args.roles
    invalid = [r for r in roles if r not in VALID_ROLES]
    if invalid:
        print(f"Invalid role(s): {', '.join(invalid)}. Must be one of: {', '.join(VALID_ROLES)}")
        sys.exit(1)

    with get_connection("office_manager") as conn:
        user = _get_user(conn, args.email)
        if not user:
            print(f"User {args.email} not found. Create it first or let them sign in via Google OAuth.")
            sys.exit(1)

        for role_name in roles:
            role_row = conn.execute(
                "SELECT id FROM dashboard_roles WHERE name = %s", (role_name,)
            ).fetchone()
            if not role_row:
                print(f"Role '{role_name}' not found in dashboard_roles table.")
                sys.exit(1)
            conn.execute("""
                INSERT INTO dashboard_user_roles (user_id, role_id, granted_by)
                VALUES (%s, %s, 'cli')
                ON CONFLICT DO NOTHING
            """, (user["id"], role_row["id"]))

        if not user["is_active"]:
            conn.execute(
                "UPDATE dashboard_users SET is_active = TRUE WHERE id = %s", (user["id"],)
            )
            print(f"Activated {args.email}.")

        current = _get_user_roles(conn, user["id"])
        print(f"Assigned roles to {args.email}: {', '.join(sorted(current))}")

def cmd_revoke(args):
    if args.role not in VALID_ROLES:
        print(f"Invalid role: {args.role}. Must be one of: {', '.join(VALID_ROLES)}")
        sys.exit(1)

    with get_connection("office_manager") as conn:
        user = _get_user(conn, args.email)
        if not user:
            print(f"User {args.email} not found.")
            sys.exit(1)

        role_row = conn.execute(
            "SELECT id FROM dashboard_roles WHERE name = %s", (args.role,)
        ).fetchone()
        result = conn.execute(
            "DELETE FROM dashboard_user_roles WHERE user_id = %s AND role_id = %s",
            (user["id"], role_row["id"]),
        )
        if result.rowcount == 0:
            print(f"{args.email} did not have role '{args.role}'.")
        else:
            print(f"Revoked role '{args.role}' from {args.email}.")

        current = _get_user_roles(conn, user["id"])
        print(f"Remaining roles: {', '.join(sorted(current)) or '(none)'}")

def cmd_set_active(args, active: bool):
    with get_connection("office_manager") as conn:
        result = conn.execute(
            "UPDATE dashboard_users SET is_active = %s WHERE email = %s",
            (active, args.email),
        )
        if result.rowcount == 0:
            print(f"User {args.email} not found.")
            sys.exit(1)
        status = "activated" if active else "deactivated"
        print(f"User {args.email} {status}.")

def main():
    parser = argparse.ArgumentParser(description="Manage dashboard RBAC users")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("list", help="List all dashboard users with their roles")

    assign_p = sub.add_parser("assign", help="Assign one or more roles to a user")
    assign_p.add_argument("email", help="User email address")
    assign_p.add_argument("roles", nargs="+", help="Roles to assign: admin finance field_ops analyst")

    revoke_p = sub.add_parser("revoke", help="Remove a single role from a user")
    revoke_p.add_argument("email", help="User email address")
    revoke_p.add_argument("role", help="Role to revoke: admin finance field_ops analyst")

    deact_p = sub.add_parser("deactivate", help="Deactivate a user (blocks login)")
    deact_p.add_argument("email", help="User email address")

    act_p = sub.add_parser("activate", help="Reactivate a user")
    act_p.add_argument("email", help="User email address")

    args = parser.parse_args()
    if args.command == "list":
        cmd_list(args)
    elif args.command == "assign":
        cmd_assign(args)
    elif args.command == "revoke":
        cmd_revoke(args)
    elif args.command == "deactivate":
        cmd_set_active(args, False)
    elif args.command == "activate":
        cmd_set_active(args, True)
    else:
        parser.print_help()
        sys.exit(1)

if __name__ == "__main__":
    main()
