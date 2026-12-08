"""`require_global_role` closes the portfolio-admin → global-admin escalation.

`admin` is a grantable *portfolio-scoped* role, and `DashboardUser.has_role()`
with no portfolio unions portfolio grants into the effective set — so a user
granted `admin` on a single portfolio satisfies `@require_role("admin")` and
could grant themselves the GLOBAL admin role via user management. The sensitive
user-CRUD/role-grant routes use `require_global_role`, which consults only global
roles (the same notion as `is_platform_admin`).
"""
from __future__ import annotations

import flask

from core import auth as auth_mod


def _user(global_roles, portfolio_roles):
    return auth_mod.DashboardUser(
        id=1, email="u@example.com", display_name="u",
        roles=frozenset(global_roles),
        portfolio_roles={p: frozenset(r) for p, r in portfolio_roles.items()},
    )


def test_portfolio_admin_is_the_escalation_gap_require_role_leaves_open():
    """Documents WHY the new decorator exists: the union makes has_role('admin') True."""
    user = _user([], {"port_a": {"admin"}})
    assert user.has_role("admin") is True          # union-satisfiable → require_role passes
    assert user.is_platform_admin is False          # but this user is NOT a platform admin
    assert "admin" not in user.roles                # no global grant


def _run_decorated(monkeypatch, user):
    app = flask.Flask(__name__)
    monkeypatch.setattr(auth_mod, "current_user", user)
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")

    @auth_mod.require_global_role("admin")
    def view():
        return "ok"

    with app.test_request_context("/api/admin/users", method="GET"):
        return view()


def test_portfolio_admin_gets_403_from_global_admin_route(monkeypatch):
    resp = _run_decorated(monkeypatch, _user([], {"port_a": {"admin"}}))
    assert isinstance(resp, tuple) and resp[1] == 403


def test_global_admin_is_allowed(monkeypatch):
    assert _run_decorated(monkeypatch, _user(["admin"], {})) == "ok"


def test_non_admin_global_role_gets_403(monkeypatch):
    resp = _run_decorated(monkeypatch, _user(["finance"], {}))
    assert isinstance(resp, tuple) and resp[1] == 403


def test_admin_crud_routes_use_require_global_role():
    """Static guard: none of the user-management routes may fall back to the
    union-satisfiable require_role('admin')."""
    import inspect
    from dashboard.blueprints import admin as admin_bp_mod

    src = inspect.getsource(admin_bp_mod)
    # Every route touching users/roles must be guarded by the global-only decorator.
    for marker in (
        'def api_admin_users(',
        'def api_admin_set_roles(',
        'def api_admin_create_user(',
        'def api_admin_reset_password(',
        'def api_admin_deactivate(',
        'def api_admin_user_portfolio_roles(',
        'def api_admin_user_portfolio_roles_put(',
    ):
        idx = src.index(marker)
        # look back a few lines for the decorator immediately above the def
        preceding = src[max(0, idx - 200):idx]
        assert "require_global_role" in preceding, f"{marker} not guarded by require_global_role"
