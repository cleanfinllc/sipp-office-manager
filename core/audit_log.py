"""
core/audit_log.py — Persistent audit trail for security-relevant dashboard actions.

Writes to rbac_audit_log in office_manager (Postgres) or falls back to
Python logging when the DB is unavailable.
"""
from __future__ import annotations

import json
import structlog

from db.connection import get_connection

logger = structlog.get_logger(__name__)

def write_audit_event(
    action: str,
    actor: str | None = None,
    target_user: str | None = None,
    detail: str | dict | None = None,
    ip_address: str | None = None,
):
    """
    Persist a single audit event.

    Parameters:
        action:       e.g. 'login', 'logout', 'role_change', 'agent_run', 'auth_failure'
        actor:        email or 'api_key' or 'system'
        target_user:  email of user being acted on (for role_change)
        detail:       free-form string or dict (auto-JSON-encoded)
        ip_address:   request IP
    """
    if isinstance(detail, dict):
        detail = json.dumps(detail)

    row = {
        "action":       action,
        "actor":        actor or "system",
        "target_user":  target_user,
        "detail":       detail,
        "ip_address":   ip_address,
    }

    try:
        with get_connection("office_manager") as conn:
            conn.execute(
                "INSERT INTO rbac_audit_log "
                "  (action, actor, target_user, detail, ip_address) "
                "VALUES (%s, %s, %s, %s, %s)",
                (row["action"], row["actor"], row["target_user"],
                 row["detail"], row["ip_address"]),
            )
    except Exception:
        logger.exception("audit_log write failed for action=%s", action)