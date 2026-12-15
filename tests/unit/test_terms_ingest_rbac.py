"""RBAC + repo-scope gates on the Asset Terms apply path (Phase 2).

Two independent gates protect `POST /api/terms/ingest/apply`, the only route in
the blueprint that WRITES owner tables:

  1. `@require_role("finance", "admin")` — the ROLE gate.
  2. `_scope_ok(document.project_co)` — the LLC gate.

The second is the one that matters and the one that was missing: a user can hold
the `finance` role and still be entitled to no portfolios at all, and until this
was fixed such a user could apply ANY document in the registry, writing rows in
three databases for LLCs they cannot even list. The route was shipped unguarded
in PR #88 and the original version of this test never noticed, because it
exercised a stub handler in a throwaway Flask app instead of the real blueprint.

So these tests mount the REAL `terms_ingest_bp` and assert on the real route.
`apply_proposals` is patched to a recording spy: a guarded route must never
reach it, which is a stronger assertion than the status code alone (a 403 that
still applied the document would pass a status-only check).
"""
from __future__ import annotations

import os
from unittest import mock

import pytest
from flask import Flask


@pytest.fixture()
def app():
    """The real blueprint, mounted on a bare app."""
    from dashboard.blueprints.terms_ingest import terms_ingest_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "rbac-test-secret"
    application.register_blueprint(terms_ingest_bp)
    return application


def _user(roles, portfolios=None, platform_admin=False):
    """A user holding *roles* through PORTFOLIO grants on *portfolios* (a
    platform admin holds admin globally). ``roles`` is not a global grant: a
    role held globally is that role on every portfolio, which is not what
    these scope tests are about."""
    u = mock.Mock()
    u.is_authenticated = True
    u.is_platform_admin = platform_admin
    u.roles = frozenset(roles) if platform_admin else frozenset()
    u.has_role.side_effect = lambda *r, portfolio=None: bool(
        frozenset(roles).intersection(r))
    u.entitled_portfolios.return_value = portfolios
    return u


class _Recorder:
    """Stand-in for agents.terms_ingestion.apply_proposals."""

    def __init__(self):
        self.calls = []

    def __call__(self, doc_id, reviewer=None):
        self.calls.append(doc_id)
        return {"applied": ["x"], "skipped": [], "status": "applied"}


def _rows(mapping):
    """Fake _conn() yielding asset_terms_documents rows from {id: project_co}."""
    conn = mock.MagicMock()

    def execute(sql, params=None):
        cur = mock.MagicMock()
        doc_id = int(params[0]) if params else None
        if doc_id in mapping:
            cur.fetchone.return_value = {"id": doc_id, "project_co": mapping[doc_id]}
        else:
            cur.fetchone.return_value = None
        return cur

    conn.execute.side_effect = execute
    ctx = mock.MagicMock()
    ctx.__enter__.return_value = conn
    ctx.__exit__.return_value = False
    return ctx


@pytest.fixture(autouse=True)
def _auth_on():
    prev = os.environ.get("DASHBOARD_REQUIRE_AUTH")
    os.environ["DASHBOARD_REQUIRE_AUTH"] = "1"
    yield
    if prev is None:
        os.environ.pop("DASHBOARD_REQUIRE_AUTH", None)
    else:
        os.environ["DASHBOARD_REQUIRE_AUTH"] = prev


def _post(app, user, doc_ids, docs, spy):
    import agents.terms_ingestion as ti
    with mock.patch("core.auth.current_user", user), \
         mock.patch("dashboard.scope.current_user", user), \
         mock.patch("dashboard.blueprints.terms_ingest._conn",
                    return_value=_rows(docs)), \
         mock.patch.object(ti, "apply_proposals", spy):
        return app.test_client().post("/api/terms/ingest/apply",
                                      json={"document_ids": doc_ids})


# ── Role gate ────────────────────────────────────────────────────────────────

def test_apply_rejects_analyst(app):
    """analyst (no finance/admin) is forbidden and never reaches apply."""
    spy = _Recorder()
    r = _post(app, _user(["analyst"]), [1], {1: "Acme Solar LLC"}, spy)
    assert r.status_code == 403
    assert spy.calls == []


# ── Scope gate — the regression this file exists for ─────────────────────────

def test_apply_denies_out_of_scope_document(app):
    """A finance user entitled to NO portfolios must not apply any document.

    This is the exact hole found in review: the role gate passes, and without
    the scope check the document is applied and rows change in three databases.
    """
    spy = _Recorder()
    user = _user(["finance"], portfolios=set())
    r = _post(app, user, [7], {7: "Acme Solar LLC"}, spy)
    assert r.status_code == 403, "out-of-scope document must be Forbidden"
    assert spy.calls == [], "apply_proposals must never run for a denied document"
    assert r.get_json()["document_ids"] == [7]


def test_apply_denies_whole_batch_when_any_document_out_of_scope(app, monkeypatch):
    """Mixed batch: nothing is applied, not even the in-scope document.

    apply_proposals commits per document, so a per-document check inside the
    loop would leave the first document written before the second was denied.
    """
    monkeypatch.setattr("dashboard.scope._portfolio_llcs",
                        lambda pf: {"Acme Solar LLC"})
    spy = _Recorder()
    user = _user(["finance"], portfolios={"port_1"})
    r = _post(app, user, [1, 2],
              {1: "Acme Solar LLC", 2: "Other Holdings LLC"}, spy)
    assert r.status_code == 403
    assert spy.calls == [], "no document may be applied when any is out of scope"
    assert r.get_json()["document_ids"] == [2]


def test_apply_admits_in_scope_document(app, monkeypatch):
    """The positive path still works — an entitled user applies their own LLC."""
    monkeypatch.setattr("dashboard.scope._portfolio_llcs",
                        lambda pf: {"Acme Solar LLC"})
    spy = _Recorder()
    user = _user(["finance"], portfolios={"port_1"})
    r = _post(app, user, [1], {1: "Acme Solar LLC"}, spy)
    assert r.status_code == 200, r.get_data(as_text=True)
    assert spy.calls == [1]


def test_apply_admits_platform_admin(app):
    """A platform admin has full data access — no portfolio entitlement needed."""
    spy = _Recorder()
    user = _user(["admin"], portfolios=set(), platform_admin=True)
    r = _post(app, user, [1], {1: "Acme Solar LLC"}, spy)
    assert r.status_code == 200, r.get_data(as_text=True)
    assert spy.calls == [1]


def test_apply_unknown_document_is_404_not_applied(app):
    spy = _Recorder()
    user = _user(["admin"], portfolios=set(), platform_admin=True)
    r = _post(app, user, [99], {1: "Acme Solar LLC"}, spy)
    assert r.status_code == 404
    assert spy.calls == []


def test_apply_requires_document_ids(app):
    spy = _Recorder()
    user = _user(["admin"], portfolios=set(), platform_admin=True)
    r = _post(app, user, [], {}, spy)
    assert r.status_code == 400
    assert spy.calls == []
