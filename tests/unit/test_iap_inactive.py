"""S5 — IAP first-seen users are created INACTIVE (pending approval).

kimi-k3 finding B1-residual: `get_or_create_iap_user` inserted new IAP users
with is_active=TRUE while the Google OAuth path creates is_active=FALSE
pending admin approval — an inconsistent first-sight policy. First sight via
IAP must be pending-approval too; the existing "no roles → 403 on guarded
routes" behavior is unchanged and `_enforce_auth` already returns 403
cleanly for the new inactive user (dashboard/app.py).
"""
from __future__ import annotations

from core import auth as auth_mod


class _FakeCursor:
    def __init__(self, one, all_=()):
        self._one = one
        self._all = all_

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _FakeConn:
    def __init__(self):
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append(sql)
        lower = sql.lower()
        if "insert into dashboard_users" in lower:
            return _FakeCursor({"id": 7})
        if "select r.name from dashboard_roles" in lower:
            return _FakeCursor(None, [])
        if "portfolio_roles" in lower:
            return _FakeCursor(None, [])
        # SELECT user by email → no existing user (first sight)
        return _FakeCursor(None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_first_seen_iap_email_created_inactive(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(auth_mod, "get_connection", lambda module: conn)

    user = auth_mod.get_or_create_iap_user("new.person@example.com")

    assert user is not None
    assert user.email == "new.person@example.com"
    assert user.is_active is False, "first-sight IAP users must be pending approval"
    assert user.roles == frozenset()

    insert_sql = next(s for s in conn.statements if "insert into dashboard_users" in s.lower())
    assert "FALSE" in insert_sql.upper(), "the INSERT must use is_active=FALSE"


def test_existing_inactive_iap_user_stays_inactive(monkeypatch):
    """A re-visit by a still-pending user must not flip them active."""

    class _ExistingConn(_FakeConn):
        def execute(self, sql, params=None):
            self.statements.append(sql)
            lower = sql.lower()
            if "select id, email, display_name, is_active" in lower:
                return _FakeCursor({"id": 3, "email": "pending@example.com",
                                    "display_name": "pending", "is_active": False})
            if "update dashboard_users" in lower:
                return _FakeCursor(None)
            if "select r.name from dashboard_roles" in lower:
                return _FakeCursor(None, [])
            if "portfolio_roles" in lower:
                return _FakeCursor(None, [])
            return _FakeCursor(None)

    monkeypatch.setattr(auth_mod, "get_connection", lambda module: _ExistingConn())
    user = auth_mod.get_or_create_iap_user("pending@example.com")
    assert user.is_active is False


def test_invalid_email_returns_none(monkeypatch):
    assert auth_mod.get_or_create_iap_user("not-an-email") is None
    assert auth_mod.get_or_create_iap_user("") is None
