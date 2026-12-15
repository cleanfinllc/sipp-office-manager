"""admin blueprint — routes extracted from dashboard/app.py."""
from flask import Blueprint
import json
import os
from core.audit_log import write_audit_event
from core.auth import (
    ACCESS_PORTFOLIO,
    portfolios_in_scope,
    require_global_role,
    require_role,
    route_roles,
)
from db.connection import get_connection
from flask import jsonify, request as flask_request, session as flask_session
from flask_login import current_user
from dashboard.scope import _has_full_data_access
from dashboard.state import (
    DASHBOARD_START,
    SERVICE_STARTS_PATH,
    VERSION,
    _PF_ROLE_NAMES,
    history,
    logger,
)

admin_bp = Blueprint("admin", __name__)

@admin_bp.route("/api/admin/users")
@require_global_role("admin")
def api_admin_users():
    """List all dashboard users with their roles (admin only)."""
    try:
        with get_connection("office_manager") as conn:
            users = conn.execute(
                "SELECT id, email, display_name, google_id, is_active, "
                "last_login_at, created_at FROM dashboard_users ORDER BY id"
            ).fetchall()
            result = []
            for u in users:
                role_rows = conn.execute(
                    "SELECT r.name FROM dashboard_roles r "
                    "JOIN dashboard_user_roles ur ON ur.role_id = r.id "
                    "WHERE ur.user_id = %s ORDER BY r.name",
                    (u["id"],),
                ).fetchall()
                result.append({
                    "id":           u["id"],
                    "email":        u["email"],
                    "display_name": u["display_name"] or "",
                    "google_id":    u["google_id"] or "",
                    "is_active":    u["is_active"],
                    "roles":        [r["name"] for r in role_rows],
                    "last_login_at": str(u["last_login_at"])[:19] if u["last_login_at"] else None,
                    "created_at":   str(u["created_at"])[:19] if u["created_at"] else None,
                })
            return jsonify(result)
    except Exception:
        logger.exception("admin users list failed")
        return jsonify({"error": "Internal server error"}), 500

@admin_bp.route("/api/admin/users/<int:user_id>/roles", methods=["PUT"])
@require_global_role("admin")
def api_admin_set_roles(user_id):
    """Replace a user's full role set and set is_active (admin only).

    Body: {"roles": ["finance", "analyst"]}  — empty list deactivates the user.
    """
    data = flask_request.get_json(silent=True) or {}
    new_roles = data.get("roles", [])
    VALID = {"admin", "finance", "field_ops", "analyst"}
    invalid = [r for r in new_roles if r not in VALID]
    if invalid:
        return jsonify({"error": f"Invalid roles: {invalid}"}), 400
    try:
        with get_connection("office_manager") as conn:
            user = conn.execute(
                "SELECT id FROM dashboard_users WHERE id = %s", (user_id,)
            ).fetchone()
            if not user:
                return jsonify({"error": "User not found"}), 404

            conn.execute(
                "DELETE FROM dashboard_user_roles WHERE user_id = %s", (user_id,)
            )
            for role_name in new_roles:
                role_row = conn.execute(
                    "SELECT id FROM dashboard_roles WHERE name = %s", (role_name,)
                ).fetchone()
                if role_row:
                    conn.execute(
                        "INSERT INTO dashboard_user_roles (user_id, role_id, granted_by) "
                        "VALUES (%s, %s, 'admin_ui') ON CONFLICT DO NOTHING",
                        (user_id, role_row["id"]),
                    )

            is_active = len(new_roles) > 0
            conn.execute(
                "UPDATE dashboard_users SET is_active = %s WHERE id = %s",
                (is_active, user_id),
            )
            actor = getattr(current_user, "email", None) or "api_key"
            write_audit_event("role_change", actor=actor,
                              target_user=str(user_id),
                              detail={"new_roles": sorted(new_roles), "is_active": is_active},
                              ip_address=flask_request.remote_addr)
            return jsonify({"ok": True, "is_active": is_active, "roles": sorted(new_roles)})
    except Exception:
        logger.exception("admin set roles failed")
        return jsonify({"error": "Internal server error"}), 500

@admin_bp.route("/api/admin/users", methods=["POST"])
@require_global_role("admin")
def api_admin_create_user():
    """Create a local-password user (admin only).

    Body: { email, display_name, password, roles: [...] }
    Password must be at least 8 characters. At least one role required.
    Returns: { ok: true, user_id }
    """
    from werkzeug.security import generate_password_hash
    data = flask_request.get_json(silent=True) or {}
    email        = (data.get("email")        or "").strip().lower()
    display_name = (data.get("display_name") or "").strip()
    password     = data.get("password") or ""
    roles        = data.get("roles") or []

    if not email or "@" not in email:
        return jsonify({"error": "Valid email required"}), 400
    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters"}), 400
    VALID = {"admin", "finance", "field_ops", "analyst"}
    invalid = [r for r in roles if r not in VALID]
    if invalid:
        return jsonify({"error": f"Invalid roles: {invalid}"}), 400
    if not roles:
        return jsonify({"error": "At least one role is required"}), 400

    pw_hash = generate_password_hash(password)
    actor = getattr(current_user, "email", None) or "api_key"
    try:
        with get_connection("office_manager") as conn:
            existing = conn.execute(
                "SELECT id FROM dashboard_users WHERE email = %s", (email,)
            ).fetchone()
            if existing:
                return jsonify({"error": "A user with that email already exists"}), 409
            cur = conn.execute(
                "INSERT INTO dashboard_users (email, display_name, password_hash, is_active) "
                "VALUES (%s, %s, %s, TRUE) RETURNING id",
                (email, display_name or email.split("@")[0], pw_hash),
            )
            new_id = cur.fetchone()["id"]
            for role_name in roles:
                role_row = conn.execute(
                    "SELECT id FROM dashboard_roles WHERE name = %s", (role_name,)
                ).fetchone()
                if role_row:
                    conn.execute(
                        "INSERT INTO dashboard_user_roles (user_id, role_id, granted_by) "
                        "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                        (new_id, role_row["id"], actor),
                    )
        write_audit_event("user_created", actor=actor, target_user=email,
                          detail={"roles": sorted(roles)},
                          ip_address=flask_request.remote_addr)
        return jsonify({"ok": True, "user_id": new_id})
    except Exception:
        logger.exception("admin create user failed")
        return jsonify({"error": "Internal server error"}), 500

@admin_bp.route("/api/admin/users/<int:user_id>", methods=["PATCH"])
@require_global_role("admin")
def api_admin_update_user(user_id):
    """Edit a user's display name and/or email (admin only).

    Body: { display_name?, email? } — at least one. A blank display_name is
    refused (it would fall back to the email everywhere it is shown). Email is
    the local-login identity, so it is validated, lower-cased and must stay
    unique (409). Google sign-in finds the user by google_id first, so a
    corrected email does not orphan a Google-linked account.
    """
    data = flask_request.get_json(silent=True) or {}
    if not isinstance(data, dict) or ("display_name" not in data and "email" not in data):
        return jsonify({"error": "Nothing to update: send display_name and/or email"}), 400

    updates = {}
    if "display_name" in data:
        name = data.get("display_name")
        if not isinstance(name, str) or not name.strip():
            return jsonify({"error": "Name cannot be blank"}), 400
        name = name.strip()
        if len(name) > 200:
            return jsonify({"error": "Name is too long (max 200 characters)"}), 400
        updates["display_name"] = name
    if "email" in data:
        email = data.get("email")
        email = email.strip().lower() if isinstance(email, str) else ""
        local, _, domain = email.partition("@")
        if not local or "." not in domain or " " in email:
            return jsonify({"error": "Valid email required"}), 400
        updates["email"] = email

    actor = getattr(current_user, "email", None) or "api_key"
    try:
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT id, email, display_name FROM dashboard_users WHERE id = %s",
                (user_id,),
            ).fetchone()
            if not row:
                return jsonify({"error": "User not found"}), 404
            if "email" in updates and updates["email"] != row["email"]:
                clash = conn.execute(
                    "SELECT id FROM dashboard_users WHERE email = %s AND id <> %s",
                    (updates["email"], user_id),
                ).fetchone()
                if clash:
                    return jsonify({"error": "A user with that email already exists"}), 409
            before = {k: row[k] for k in updates}
            sets = ", ".join(f"{col} = %s" for col in updates)  # columns from a fixed set above
            conn.execute(
                f"UPDATE dashboard_users SET {sets} WHERE id = %s",
                (*updates.values(), user_id),
            )
        write_audit_event("user_updated", actor=actor, target_user=str(user_id),
                          detail={"before": before, "after": updates},
                          ip_address=flask_request.remote_addr)
        return jsonify({"ok": True, "id": user_id, **updates})
    except Exception:
        logger.exception("admin update user failed")
        return jsonify({"error": "Internal server error"}), 500

@admin_bp.route("/api/admin/users/<int:user_id>/password", methods=["PUT"])
@require_global_role("admin")
def api_admin_reset_password(user_id):
    """Reset a user's local password (admin only).

    Body: { password }  — minimum 8 characters.
    """
    from werkzeug.security import generate_password_hash
    data = flask_request.get_json(silent=True) or {}
    password = data.get("password") or ""
    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters"}), 400
    pw_hash = generate_password_hash(password)
    actor = getattr(current_user, "email", None) or "api_key"
    try:
        with get_connection("office_manager") as conn:
            result = conn.execute(
                "UPDATE dashboard_users SET password_hash = %s WHERE id = %s",
                (pw_hash, user_id),
            )
            if result.rowcount == 0:
                return jsonify({"error": "User not found"}), 404
        write_audit_event("password_reset", actor=actor, target_user=str(user_id),
                          ip_address=flask_request.remote_addr)
        return jsonify({"ok": True})
    except Exception:
        logger.exception("admin reset password failed")
        return jsonify({"error": "Internal server error"}), 500

@admin_bp.route("/api/admin/users/<int:user_id>", methods=["DELETE"])
@require_global_role("admin")
def api_admin_deactivate(user_id):
    """Deactivate a user and clear their roles (admin only)."""
    try:
        with get_connection("office_manager") as conn:
            result = conn.execute(
                "UPDATE dashboard_users SET is_active = FALSE WHERE id = %s",
                (user_id,),
            )
            if result.rowcount == 0:
                return jsonify({"error": "User not found"}), 404
            conn.execute(
                "DELETE FROM dashboard_user_roles WHERE user_id = %s", (user_id,)
            )
            return jsonify({"ok": True})
    except Exception:
        logger.exception("admin deactivate failed")
        return jsonify({"error": "Internal server error"}), 500

@admin_bp.route("/api/system")
@require_role("admin", "finance", "field_ops", "analyst")
def api_system():
    scheduler_started_at = None
    try:
        if SERVICE_STARTS_PATH.exists():
            with open(SERVICE_STARTS_PATH) as f:
                data = json.load(f)
            scheduler_started_at = data.get("scheduler_started_at")
    except Exception:
        pass
    return jsonify({
        "version": VERSION,
        "dashboard_started_at": DASHBOARD_START.isoformat(),
        "scheduler_started_at": scheduler_started_at,
        # On Cloud Run there is no scheduler process to report a start time:
        # agents are triggered by Cloud Scheduler. The header said
        # "scheduler: unknown" in production, which reads as a fault.
        "scheduler_kind": "cloud_scheduler" if os.environ.get("K_SERVICE") else "local",
    })

@admin_bp.route("/api/system/jobs")
@require_role("admin", "finance", "field_ops", "analyst")
def api_system_jobs():
    from core.job_status import read_all_status
    jobs = read_all_status()
    return jsonify({
        "warehouse": jobs.get("warehouse"),
        "rag_index": jobs.get("rag_index"),
        # Every tracked job, so one whose status stopped updating is visible.
        "all": jobs,
    })

@admin_bp.route("/api/stats")
@require_role("admin", "finance", "field_ops", "analyst")
def api_stats():
    return jsonify(history.get_stats())

@admin_bp.route("/api/portfolios")
@require_role("admin", "finance", "field_ops", "analyst", access=ACCESS_PORTFOLIO)
def api_portfolios():
    """Return portfolios list with their Project Cos for the dashboard switcher.

    Reads through config_loader so the real tenant data in the local-first
    tier (config/local/*.json) is used, not the tracked CHANGE_ME placeholders.
    """
    try:
        from core.config_loader import get_config
        pf_cfg = get_config("portfolios").get("portfolios", [])
        ent_cfg = get_config("entities").get("entities", [])
    except Exception:
        return jsonify([])
    # Build portfolio_id -> list of project_cos
    pf_sites = {}
    for e in ent_cfg:
        pid = e.get("portfolio_id", "")
        if pid:
            pf_sites.setdefault(pid, []).append(e.get("legal_name", ""))
    # Phase 8: non-platform-admin users only see their entitled portfolios
    # (a role held globally is that role on every portfolio -> None = all)
    entitled = None
    if not _has_full_data_access() and current_user.is_authenticated:
        entitled = portfolios_in_scope(current_user, route_roles())
    result = []
    for p in pf_cfg:
        if entitled is not None and p["id"] not in entitled:
            continue
        result.append({
            "config_id": p["id"],
            "legal_name": p["legal_name"],
            "short_name": p.get("short_name", p["legal_name"]),
            "type": p.get("type", "holding_company"),
            "project_cos": pf_sites.get(p["id"], []),
        })
    return jsonify(result)

@admin_bp.route("/api/admin/users/<int:uid>/portfolio-roles", methods=["GET"])
@require_global_role("admin")
def api_admin_user_portfolio_roles(uid: int):
    """Per-portfolio role grants for one user: {port_1: ["finance"], ...}."""
    try:
        with get_connection("office_manager") as conn:
            rows = conn.execute(
                "SELECT portfolio_config_id, role_name FROM user_portfolio_roles "
                "WHERE user_id = %s", (uid,)
            ).fetchall()
        out = {}
        for r in rows:
            out.setdefault(r["portfolio_config_id"], []).append(r["role_name"])
        return jsonify({p: sorted(v) for p, v in out.items()})
    except Exception:
        logger.exception("portfolio-roles GET failed")
        return jsonify({}), 500

def _restricted_admin_portfolios() -> set:
    """Restricted portfolios the caller holds `admin` ON (an explicit grant).
    The API key and auth-off dev hold none."""
    if flask_session.get("api_key_auth") or not getattr(current_user, "is_authenticated", False):
        return set()
    grants = getattr(current_user, "portfolio_roles", None)
    if not isinstance(grants, dict):
        return set()
    return {pf for pf, roles in grants.items() if "admin" in set(roles)}

@admin_bp.route("/api/admin/users/<int:uid>/portfolio-roles", methods=["PUT"])
@require_global_role("admin")
def api_admin_user_portfolio_roles_put(uid: int):
    """Replace a user's per-portfolio role grants (platform-admin only)."""
    data = flask_request.get_json(silent=True) or {}
    # config_loader, never the tracked file: that one holds the CHANGE_ME
    # template, so every real portfolio id was "unknown portfolio" here.
    from core.portfolio import all_portfolio_ids, restricted_portfolio_ids
    valid_pf = all_portfolio_ids()
    restricted = restricted_portfolio_ids()
    grants = []
    for pf, roles in data.items():
        if pf not in valid_pf:
            return jsonify({"error": f"unknown portfolio {pf}"}), 400
        for role in roles or []:
            if role not in _PF_ROLE_NAMES:
                return jsonify({"error": f"invalid role {role}"}), 400
            grants.append((pf, role))
    actor = getattr(current_user, "email", None) or "api_key"
    try:
        with get_connection("office_manager") as conn:
            before = conn.execute(
                "SELECT portfolio_config_id, role_name FROM user_portfolio_roles "
                "WHERE user_id = %s", (uid,)
            ).fetchall()
            # Only someone who already administers a RESTRICTED portfolio may
            # change who is on it. Otherwise any platform admin (and the API
            # key) could grant themselves the one portfolio the restriction
            # keeps from them. The first grant on a restricted portfolio is
            # therefore made in the database by the operator.
            mine = _restricted_admin_portfolios()
            was = {(r["portfolio_config_id"], r["role_name"]) for r in before}
            touched = {pf for pf, _ in was.symmetric_difference(grants)
                       if pf in restricted}
            refused = sorted(touched - mine)
            if refused:
                return jsonify({"error": "restricted portfolio: only its own admin "
                                         "can change who is on it",
                                "portfolios": refused}), 403
            conn.execute("DELETE FROM user_portfolio_roles WHERE user_id = %s", (uid,))
            for pf, role in grants:
                conn.execute(
                    "INSERT INTO user_portfolio_roles "
                    "(user_id, portfolio_config_id, role_name, granted_by) "
                    "VALUES (%s, %s, %s, %s)",
                    (uid, pf, role, actor),
                )
        try:
            write_audit_event(
                "portfolio_roles_change", actor=actor,
                detail=f"user={uid} before={[(r['portfolio_config_id'], r['role_name']) for r in before]} after={grants}",
            )
        except Exception:
            pass
        return jsonify({"ok": True, "granted": len(grants)})
    except Exception:
        logger.exception("portfolio-roles PUT failed")
        return jsonify({"error": "Internal server error"}), 500
