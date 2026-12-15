"""
core/auth.py — Flask-Login User class, RBAC helpers, and @require_role decorator.

Roles: admin, finance, field_ops, analyst (flat, not hierarchical).
All DB access uses get_connection("office_manager") / psycopg2 — no SQLAlchemy.
"""
from __future__ import annotations

import functools
import structlog
import os
from typing import Optional

from flask import g as flask_g, jsonify, redirect, request as flask_request, session as flask_session
from flask_login import LoginManager, UserMixin, current_user

from db.connection import get_connection

logger = structlog.get_logger(__name__)

VALID_ROLES = frozenset({"admin", "finance", "field_ops", "analyst"})

def _get_tenant_domain():
    """Load oauth_allowed_domain from tenant.json (config, not code)."""
    try:
        from core.config_loader import get_config
        return get_config("tenant").get("oauth_allowed_domain", "")
    except Exception:
        return ""

OAUTH_ALLOWED_DOMAIN = os.environ.get("OAUTH_ALLOWED_DOMAIN") or _get_tenant_domain()

login_manager = LoginManager()

class DashboardUser(UserMixin):
    """Flask-Login compatible user backed by dashboard_users + junction tables."""

    def __init__(self, id: int, email: str, display_name: str,
                 roles: frozenset, is_active: bool = True,
                 portfolio_roles: dict | None = None):
        self.id           = id
        self.email        = email
        self.display_name = display_name or email
        self.roles        = roles          # frozenset of GLOBAL role name strings
        # portfolio config_id -> frozenset of role names (Phase 8)
        self.portfolio_roles = portfolio_roles or {}
        self._is_active   = is_active

    def get_id(self) -> str:
        return str(self.id)

    @property
    def is_active(self) -> bool:
        return self._is_active

    @property
    def is_platform_admin(self) -> bool:
        """Global 'admin' role = platform tier (all portfolios, user mgmt)."""
        return "admin" in self.roles

    def has_role(self, *roles: str, portfolio: str | None = None) -> bool:
        """Return True if user holds ANY of the given roles.

        portfolio=None  → global roles ∪ union of all portfolio-scoped roles
                          (endpoint-level access; data is then scope-filtered).
        portfolio='X'   → roles granted on portfolio X only, plus platform admin.
        """
        if self.is_platform_admin:
            return True
        if portfolio:
            return bool(self.portfolio_roles.get(portfolio, frozenset())
                        .intersection(roles))
        effective = set(self.roles)
        for granted in self.portfolio_roles.values():
            effective |= granted
        return bool(effective.intersection(roles))

    def entitled_portfolios(self, *roles: str) -> set[str] | None:
        """Portfolio config_ids the user may access (holding any of *roles*;
        all grants when no roles given). Platform admin → None (= every portfolio)."""
        if self.is_platform_admin:
            return None
        if not roles:
            return {p for p, granted in self.portfolio_roles.items() if granted}
        return {p for p, granted in self.portfolio_roles.items()
                if granted.intersection(roles)}

    def to_dict(self) -> dict:
        return {
            "id":           self.id,
            "email":        self.email,
            "display_name": self.display_name,
            "roles":        sorted(self.roles),
            "portfolio_roles": {p: sorted(r) for p, r in self.portfolio_roles.items()},
            "is_platform_admin": self.is_platform_admin,
            "is_api_key":   False,
        }

# ── DB helpers ─────────────────────────────────────────────────────────────────

def _load_portfolio_roles(conn, user_id: int) -> dict:
    """portfolio config_id -> frozenset of role names (Phase 8)."""
    try:
        rows = conn.execute(
            "SELECT portfolio_config_id, role_name FROM user_portfolio_roles "
            "WHERE user_id = %s",
            (user_id,),
        ).fetchall()
    except Exception:
        # table may not exist yet on an un-migrated DB — degrade to no grants
        logger.debug("user_portfolio_roles unavailable for user %s", user_id)
        return {}
    out: dict = {}
    for r in rows:
        out.setdefault(r["portfolio_config_id"], set()).add(r["role_name"])
    return {p: frozenset(s) for p, s in out.items()}

def _load_roles(conn, user_id: int) -> frozenset:
    rows = conn.execute(
        "SELECT r.name FROM dashboard_roles r "
        "JOIN dashboard_user_roles ur ON ur.role_id = r.id "
        "WHERE ur.user_id = %s",
        (user_id,),
    ).fetchall()
    return frozenset(r["name"] for r in rows)

def load_user_by_id(user_id: int) -> Optional[DashboardUser]:
    """Load user + roles from DB. Used by Flask-Login user_loader."""
    try:
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT id, email, display_name, is_active "
                "FROM dashboard_users WHERE id = %s",
                (user_id,),
            ).fetchone()
            if not row or not row["is_active"]:
                return None
            roles = _load_roles(conn, row["id"])
            return DashboardUser(
                id=row["id"],
                email=row["email"],
                display_name=row["display_name"] or row["email"],
                roles=roles,
                is_active=True,
                portfolio_roles=_load_portfolio_roles(conn, row["id"]),
            )
    except Exception:
        logger.exception("Failed to load user id=%s", user_id)
        return None

def get_or_create_iap_user(email: str) -> Optional[DashboardUser]:
    """
    Find or create a user from a GCP IAP-validated request.

    IAP has already authenticated the user at the load-balancer level (requires
    roles/iap.httpsResourceAccessor in GCP IAM), so the OAUTH_ALLOWED_DOMAIN
    check does not apply here. S5: new IAP users are created is_active=FALSE
    with NO roles — first sight is pending-approval, exactly like the Google
    OAuth path — and an admin still has to approve them via User Management.
    """
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return None
    try:
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT id, email, display_name, is_active "
                "FROM dashboard_users WHERE email = %s",
                (email,),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE dashboard_users SET last_login_at = NOW() WHERE id = %s",
                    (row["id"],),
                )
                roles = _load_roles(conn, row["id"])
                return DashboardUser(
                    id=row["id"], email=row["email"],
                    display_name=row["display_name"] or email,
                    roles=roles, is_active=bool(row["is_active"]),
                    portfolio_roles=_load_portfolio_roles(conn, row["id"]),
                )
            # First sight via IAP — pending approval (is_active=FALSE), no roles
            cur = conn.execute(
                "INSERT INTO dashboard_users (email, display_name, is_active) "
                "VALUES (%s, %s, FALSE) RETURNING id",
                (email, email.split("@")[0]),
            )
            new_id = cur.fetchone()["id"]
            logger.info("IAP user auto-created: %s (inactive, pending approval)", email)
            return DashboardUser(
                id=new_id, email=email, display_name=email.split("@")[0],
                roles=frozenset(), is_active=False,
            )
    except Exception:
        logger.exception("get_or_create_iap_user failed for %s", email)
        return None

def get_or_create_user(email: str, google_id: str,
                       display_name: str) -> Optional[DashboardUser]:
    """
    Find or create a user from a Google OAuth sign-in.

    New users are created with is_active=FALSE and no roles (pending admin approval).
    Exception: email matching DASHBOARD_ADMIN_EMAIL env var → is_active=TRUE, role=admin.

    Returns None if the domain is disallowed or a DB error occurs.
    """
    def _get_tenant_domain():
        try:
            from core.config_loader import get_config
            return get_config("tenant").get("oauth_allowed_domain", "")
        except Exception:
            return ""

    allowed_domain = (os.environ.get("OAUTH_ALLOWED_DOMAIN") or _get_tenant_domain()).lower().strip()
    if allowed_domain and not email.lower().endswith(f"@{allowed_domain}"):
        logger.warning("OAuth login rejected: %s not in allowed domain %s", email, allowed_domain)
        return None

    admin_email = os.environ.get("DASHBOARD_ADMIN_EMAIL", "").lower().strip()
    is_bootstrap_admin = bool(admin_email) and email.lower() == admin_email

    try:
        with get_connection("office_manager") as conn:
            # Look up by google_id first (stable across email changes), then email
            row = conn.execute(
                "SELECT id, email, display_name, is_active "
                "FROM dashboard_users WHERE google_id = %s OR email = %s LIMIT 1",
                (google_id, email),
            ).fetchone()

            if row:
                # Google's name only fills a BLANK display_name: an admin's
                # edit on the Admin page must survive the user's next sign-in.
                conn.execute(
                    "UPDATE dashboard_users "
                    "SET google_id = %s, "
                    "    display_name = COALESCE(NULLIF(display_name, ''), %s), "
                    "    last_login_at = NOW() "
                    "WHERE id = %s",
                    (google_id, display_name, row["id"]),
                )
                roles = _load_roles(conn, row["id"])
                return DashboardUser(
                    id=row["id"],
                    email=row["email"],
                    display_name=row["display_name"] or display_name or email,
                    roles=roles,
                    is_active=bool(row["is_active"]),
                    portfolio_roles=_load_portfolio_roles(conn, row["id"]),
                )

            # New user
            cur = conn.execute(
                "INSERT INTO dashboard_users (email, display_name, google_id, is_active) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                (email, display_name, google_id, is_bootstrap_admin),
            )
            new_id = cur.fetchone()["id"]

            if is_bootstrap_admin:
                role_row = conn.execute(
                    "SELECT id FROM dashboard_roles WHERE name = 'admin'"
                ).fetchone()
                if role_row:
                    conn.execute(
                        "INSERT INTO dashboard_user_roles (user_id, role_id, granted_by) "
                        "VALUES (%s, %s, 'bootstrap')",
                        (new_id, role_row["id"]),
                    )
                logger.info("Bootstrap admin created: %s", email)

            roles = _load_roles(conn, new_id)
            return DashboardUser(
                id=new_id,
                email=email,
                display_name=display_name or email,
                roles=roles,
                is_active=is_bootstrap_admin,
            )

    except Exception:
        logger.exception("get_or_create_user failed for %s", email)
        return None

def authenticate_local_user(email: str, password: str) -> "Optional[DashboardUser]":
    """Verify email + password for local (non-OAuth) login.

    Returns a fully-loaded DashboardUser if credentials are valid and the
    account is active. Returns None for any failure (wrong password, inactive
    account, no password set) without distinguishing the reason to the caller.
    """
    from werkzeug.security import check_password_hash
    email = (email or "").strip().lower()
    if not email or not password:
        return None
    try:
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT id, is_active, password_hash "
                "FROM dashboard_users WHERE email = %s",
                (email,),
            ).fetchone()
    except Exception:
        logger.exception("authenticate_local_user DB error for %s", email)
        return None
    if not row or not row["is_active"] or not row["password_hash"]:
        return None
    if not check_password_hash(row["password_hash"], password):
        return None
    return load_user_by_id(str(row["id"]))

# ── Flask-Login setup ──────────────────────────────────────────────────────────

def init_login_manager(app):
    """Register login_manager with the app. Call once after app is created."""
    login_manager.init_app(app)
    login_manager.login_view = "login_page"

    @login_manager.user_loader
    def load_user(user_id: str):
        return load_user_by_id(int(user_id))

# ── @require_role decorator ────────────────────────────────────────────────────

# How a route treats portfolio-scoped role grants.
#
#   ACCESS_GLOBAL     (the default) only a GLOBAL role opens the route. A grant
#                     on one portfolio never does: the route returns or changes
#                     tenant-wide data, so a portfolio user must not reach it.
#   ACCESS_PORTFOLIO  a grant on a portfolio opens the route, and the route body
#                     MUST narrow what it reads and writes to the caller's
#                     portfolios (dashboard/scope.py).
#   ACCESS_SELF       any holder of the role; the route touches only the
#                     caller's own records and no portfolio data.
#
# Default-deny is the point: a route written without thinking about portfolios
# is closed to portfolio users. tests/unit/test_route_portfolio_access.py pins
# that every ACCESS_PORTFOLIO route applies a scope helper and that
# ACCESS_SELF is a short, reviewed list.
ACCESS_GLOBAL = "global"
ACCESS_PORTFOLIO = "portfolio"
ACCESS_SELF = "self"
_ACCESS_MODES = frozenset({ACCESS_GLOBAL, ACCESS_PORTFOLIO, ACCESS_SELF})


def _explicit_grants(user, roles) -> set[str]:
    """Portfolios where *user* was granted one of *roles* on the portfolio
    itself (never implied by a global role)."""
    grants = getattr(user, "portfolio_roles", None)
    if not isinstance(grants, dict):
        return set()
    return {p for p, held in grants.items() if set(held).intersection(roles)}


def global_scope(explicit: set[str] = frozenset()) -> set[str] | None:
    """What a GLOBAL grant reaches: every portfolio that is not restricted,
    plus the restricted ones in *explicit*. ``None`` = every portfolio (no
    restricted portfolio is left out)."""
    from core.portfolio import all_portfolio_ids, restricted_portfolio_ids
    hidden = restricted_portfolio_ids() - set(explicit)
    if not hidden:
        return None
    return (all_portfolio_ids() - hidden) | set(explicit)


def portfolios_in_scope(user, roles=()) -> set[str] | None:
    """Portfolio config ids *user* may act on while holding any of *roles*.

    ``None`` means every portfolio. A role held GLOBALLY (and a platform
    admin) is that role on every portfolio that is not RESTRICTED; a
    restricted portfolio (portfolios.json ``access: restricted``) is reached
    only through a grant on that portfolio itself, whoever the user is.
    Without a global role: the portfolios where one of the roles was granted,
    possibly none. A grant of a DIFFERENT role does not count: an analyst on
    one portfolio is not finance there.
    """
    roles = tuple(roles) or tuple(VALID_ROLES)
    is_admin = getattr(user, "is_platform_admin", False)
    if is_admin or set(getattr(user, "roles", ()) or ()).intersection(roles):
        # A platform admin's own grant on a restricted portfolio counts for
        # any route there, as admin does everywhere else.
        wanted = tuple(roles) + (("admin",) if is_admin else ())
        return global_scope(_explicit_grants(user, wanted))
    granted = user.entitled_portfolios(*roles)
    return set(granted) if granted is not None else None


def route_roles() -> tuple:
    """The roles the current route was declared with (set by require_role)."""
    try:
        return tuple(getattr(flask_g, "sipp_route_roles", ()) or ())
    except RuntimeError:        # outside a request
        return ()


def _requested_portfolio():
    """The portfolio a request names (?portfolio= or the JSON body's key)."""
    return flask_request.args.get("portfolio") or (
        (flask_request.get_json(silent=True) or {}).get("portfolio")
        if flask_request.method in ("POST", "PUT", "PATCH", "DELETE") else None)


def _portfolio_refused(pf, allowed) -> bool:
    return bool(pf) and pf != "all" and allowed is not None and pf not in allowed


def require_role(*roles: str, access: str = ACCESS_GLOBAL):
    """
    Route decorator enforcing role membership.

    ``access`` says what a PORTFOLIO-scoped grant is worth on this route (see
    the ACCESS_* notes above). The default is ACCESS_GLOBAL: only a global
    role passes.

    API key sessions (flask_session["api_key_auth"]=True) receive an implicit
    admin role — the role check is still applied so future changes to the
    API key role mapping will be enforced automatically.

    Usage:
        @app.route("/api/example")
        @require_role("admin", "finance", access=ACCESS_PORTFOLIO)
        def api_example():
            rows = _pf_filter(rows)
    """
    if access not in _ACCESS_MODES:
        raise ValueError(f"require_role: unknown access mode {access!r}")

    def decorator(f):
        @functools.wraps(f)
        def wrapped(*args, **kwargs):
            flask_g.sipp_route_roles = roles
            # When auth is globally disabled (local dev), skip all checks.
            if os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") == "0":
                return f(*args, **kwargs)
            # API key / GCP IAP callers: apply role check with implicit admin
            if flask_session.get("api_key_auth"):
                api_key_roles = {"admin"}
                if roles and not api_key_roles.intersection(roles):
                    return jsonify({"error": "Forbidden — insufficient role"}), 403
                # The shared key is a global admin: it reaches no restricted
                # portfolio, so naming one is refused like any other caller.
                if _portfolio_refused(_requested_portfolio(), global_scope()):
                    return jsonify({"error": "Forbidden — portfolio not permitted"}), 403
                return f(*args, **kwargs)
            if not current_user.is_authenticated:
                if flask_request.path.startswith("/api/"):
                    return jsonify({"error": "Unauthorized"}), 401
                return redirect("/login")
            if current_user.is_platform_admin:
                if _portfolio_refused(_requested_portfolio(),
                                      portfolios_in_scope(current_user, roles)):
                    return jsonify({"error": "Forbidden — portfolio not permitted"}), 403
                return f(*args, **kwargs)
            holds_globally = bool(set(current_user.roles).intersection(roles))
            if access == ACCESS_GLOBAL:
                # Tenant-wide route: a portfolio grant is deliberately ignored.
                if not holds_globally:
                    return jsonify({"error": "Forbidden — insufficient role"}), 403
                return f(*args, **kwargs)
            if access == ACCESS_SELF:
                if not current_user.has_role(*roles):
                    return jsonify({"error": "Forbidden — insufficient role"}), 403
                return f(*args, **kwargs)
            # ACCESS_PORTFOLIO. A specific ?portfolio= request requires one of
            # the route's roles on THAT portfolio.
            if not current_user.has_role(*roles):
                return jsonify({"error": "Forbidden — insufficient role"}), 403
            if _portfolio_refused(_requested_portfolio(),
                                  portfolios_in_scope(current_user, roles)):
                return jsonify({"error": "Forbidden — portfolio not permitted"}), 403
            return f(*args, **kwargs)
        wrapped._sipp_access = access
        wrapped._sipp_roles = roles
        return wrapped
    return decorator

def require_global_role(*roles: str):
    """Route decorator enforcing a GLOBAL (platform-tier) role.

    Unlike ``require_role``, a portfolio-scoped grant never satisfies this
    check. ``has_role()`` with no portfolio unions portfolio grants into the
    effective role set, so a user granted e.g. ``admin`` on a single portfolio
    would otherwise pass ``@require_role("admin")`` on platform-wide routes and
    could escalate to global admin via user management. Sensitive routes
    (user CRUD, role grants) must use THIS decorator so only a genuine global
    role — the same notion as ``is_platform_admin`` — is accepted.

    API-key sessions still receive implicit global admin (they are the shared
    platform credential); ``DASHBOARD_REQUIRE_AUTH=0`` still disables checks.
    """
    def decorator(f):
        @functools.wraps(f)
        def wrapped(*args, **kwargs):
            if os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") == "0":
                return f(*args, **kwargs)
            if flask_session.get("api_key_auth"):
                api_key_roles = {"admin"}
                if not roles or api_key_roles.intersection(roles):
                    return f(*args, **kwargs)
                return jsonify({"error": "Forbidden — insufficient role"}), 403
            if not current_user.is_authenticated:
                if flask_request.path.startswith("/api/"):
                    return jsonify({"error": "Unauthorized"}), 401
                return redirect("/login")
            # GLOBAL roles only — portfolio grants are deliberately ignored.
            if not set(current_user.roles).intersection(roles):
                return jsonify({"error": "Forbidden — insufficient role"}), 403
            return f(*args, **kwargs)
        wrapped._sipp_access = ACCESS_GLOBAL
        wrapped._sipp_roles = roles
        return wrapped
    return decorator
