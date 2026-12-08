"""The AP "Fetch from email" trigger: fixed argv, one at a time, honest counts.

`POST /api/ap/fetch-mail` lets a FINANCE user start an agent run, which
`/api/execute/<agent_key>` deliberately reserves for admins. The two are not the
same act and the difference is the whole safety argument: `/api/execute` accepts
an arbitrary flag dictionary and turns it into argv, while this route's argv is
a server-side constant a caller cannot influence. If that ever stops being true,
finance has gained the ability to run arbitrary agent invocations.

The rest is about not lying to the operator: never dispatch two overlapping
fetches, and never count someone else's rows as "arrived from email".
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from unittest import mock

import pytest
from flask import Flask


@pytest.fixture()
def app():
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "ap-fetch-test-secret"
    application.register_blueprint(ap_bp)
    return application


def _user(roles):
    u = mock.Mock()
    u.is_authenticated = True
    u.is_platform_admin = "admin" in roles
    u.roles = frozenset(roles)
    u.email = "someone@example.com"
    u.has_role.side_effect = lambda *r, portfolio=None: bool(frozenset(roles).intersection(r))
    u.entitled_portfolios.return_value = None
    return u


@pytest.fixture(autouse=True)
def _auth_on():
    prev = os.environ.get("DASHBOARD_REQUIRE_AUTH")
    os.environ["DASHBOARD_REQUIRE_AUTH"] = "1"
    yield
    if prev is None:
        os.environ.pop("DASHBOARD_REQUIRE_AUTH", None)
    else:
        os.environ["DASHBOARD_REQUIRE_AUTH"] = prev


def _conn(answers):
    """Fake connection returning canned single-row answers per SQL fragment."""
    conn = mock.MagicMock()

    def execute(sql, params=None):
        cur = mock.MagicMock()
        cur.fetchone.return_value = next(
            (row for frag, row in answers.items() if frag in " ".join(sql.split())), None)
        return cur

    conn.execute.side_effect = execute
    ctx = mock.MagicMock()
    ctx.__enter__.return_value = conn
    ctx.__exit__.return_value = False
    return ctx


class _Dispatch:
    """Stand-in for the cloud/local dispatchers; records the argv it was handed."""

    def __init__(self):
        self.calls = []

    def cloud(self, agent_key, cli_args):
        self.calls.append((agent_key, list(cli_args)))
        return {"status": "queued", "job_name": "sipp-ap-checker", "execution_name": "exec-1"}

    def local(self, agent_key, script_path, cli_args):
        self.calls.append((agent_key, list(cli_args)))
        return 4242, mock.MagicMock(), object()


def _post(app, user, *, mode="cloud", last_run=None, dispatch=None,
          max_invoice=100, max_run=900):
    import dashboard.blueprints.ap as ap
    dispatch = dispatch or _Dispatch()
    hist = mock.MagicMock()
    hist.get_last_run.return_value = last_run
    answers = {
        "COALESCE(MAX(id), 0) AS max_id FROM invoices": {"max_id": max_invoice},
        "COALESCE(MAX(id), 0) AS max_id FROM runs": {"max_id": max_run},
    }
    with mock.patch("core.auth.current_user", user), \
         mock.patch.object(ap, "history", hist), \
         mock.patch.object(ap, "agent_dispatch_mode", lambda: mode), \
         mock.patch.object(ap, "get_connection", lambda _m: _conn(answers)), \
         mock.patch.object(ap, "write_audit_event", mock.MagicMock()), \
         mock.patch.object(ap, "_trigger_cloud_run_job", dispatch.cloud), \
         mock.patch.object(ap, "_start_local_agent", dispatch.local), \
         mock.patch.object(ap, "_iap_actor", lambda: "someone@example.com"):
        return app.test_client().post("/api/ap/fetch-mail", json={}), dispatch


# ── The capability boundary ──────────────────────────────────────────────────

def test_finance_may_trigger_a_fetch(app):
    r, _ = _post(app, _user(["finance"]))
    assert r.status_code == 200 and r.get_json()["ok"] is True


def test_analyst_may_not(app):
    r, dispatch = _post(app, _user(["analyst"]))
    assert r.status_code == 403
    assert dispatch.calls == [], "a denied request must never dispatch an agent"


def test_the_argv_is_fixed_and_client_supplied_flags_are_ignored(app):
    """The safety argument for letting finance in. Do not let a body reach argv."""
    import dashboard.blueprints.ap as ap
    dispatch = _Dispatch()
    hist = mock.MagicMock()
    hist.get_last_run.return_value = None
    answers = {"COALESCE(MAX(id), 0) AS max_id FROM invoices": {"max_id": 1},
               "COALESCE(MAX(id), 0) AS max_id FROM runs": {"max_id": 1}}
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "history", hist), \
         mock.patch.object(ap, "agent_dispatch_mode", lambda: "cloud"), \
         mock.patch.object(ap, "get_connection", lambda _m: _conn(answers)), \
         mock.patch.object(ap, "write_audit_event", mock.MagicMock()), \
         mock.patch.object(ap, "_trigger_cloud_run_job", dispatch.cloud), \
         mock.patch.object(ap, "_iap_actor", lambda: "x@example.com"):
        app.test_client().post("/api/ap/fetch-mail",
                               json={"flags": {"status": True}, "cli_args": ["--rm-rf"]})
    assert dispatch.calls == [("ap_checker", ["--no-summary"])]


# ── Concurrency guard ────────────────────────────────────────────────────────

def _running(minutes_ago):
    return {"id": 77, "status": "running",
            "started_at": (datetime.now() - timedelta(minutes=minutes_ago)).isoformat()}


def test_a_live_run_blocks_a_second_fetch(app):
    r, dispatch = _post(app, _user(["admin"]), last_run=_running(2))
    assert r.status_code == 409
    assert dispatch.calls == [], "must not dispatch while a run is in flight"
    assert r.get_json()["run_id"] == 77


def test_a_stranded_run_does_not_block_forever(app):
    """reap_orphaned_runs only clears strays after SIX HOURS.

    Keying purely on status='running' would let one container rebuild mid-run
    lock the button out for the rest of the day.
    """
    r, dispatch = _post(app, _user(["admin"]), last_run=_running(45))
    assert r.status_code == 200
    assert dispatch.calls == [("ap_checker", ["--no-summary"])]


def test_a_finished_run_does_not_block(app):
    r, _ = _post(app, _user(["admin"]),
                 last_run={"id": 9, "status": "success",
                           "started_at": datetime.now().isoformat()})
    assert r.status_code == 200


# ── Watermarks ───────────────────────────────────────────────────────────────

def test_both_watermarks_are_returned_for_the_poller(app):
    r, _ = _post(app, _user(["admin"]), max_invoice=512, max_run=3001)
    body = r.get_json()
    assert body["since_invoice_id"] == 512
    assert body["since_run_id"] == 3001, (
        "run correlation uses a SERIAL id, not a timestamp: runs.started_at is a "
        "naive container-local datetime written by whichever container ran the "
        "agent, so a timestamp comparison spans two clock domains"
    )


def test_local_mode_reports_its_run_id(app):
    r, _ = _post(app, _user(["admin"]), mode="local")
    body = r.get_json()
    assert body["mode"] == "local" and body["run_id"] == 4242


def test_an_unwired_cloud_is_a_501_not_a_crash(app):
    r, dispatch = _post(app, _user(["admin"]), mode="azure")
    assert r.status_code == 501
    assert dispatch.calls == []


# ── The status poll ──────────────────────────────────────────────────────────

def test_manual_imports_are_not_counted_as_arriving_from_email(app):
    """api_ap_inbox_import writes rows with gmail_message_id='manual:<sha>'.

    A triage import running alongside a fetch would otherwise be reported as
    invoices the mailbox delivered.
    """
    import dashboard.blueprints.ap as ap
    seen = []

    def _capture(_module):
        conn = mock.MagicMock()

        def execute(sql, params=None):
            seen.append(" ".join(sql.split()))
            cur = mock.MagicMock()
            cur.fetchone.return_value = {"invoices": 0, "review": 0, "id": 1}
            return cur

        conn.execute.side_effect = execute
        ctx = mock.MagicMock()
        ctx.__enter__.return_value = conn
        ctx.__exit__.return_value = False
        return ctx

    hist = mock.MagicMock()
    hist.get_run.return_value = None
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "history", hist), \
         mock.patch.object(ap, "get_connection", _capture):
        r = app.test_client().get(
            "/api/ap/fetch-mail/status?since_invoice_id=10&since_run_id=20")
    assert r.status_code == 200
    counts = [q for q in seen if "FROM invoices" in q]
    assert counts, "the status route must count invoices"
    assert all("NOT LIKE 'manual:%'" in q for q in counts)


def test_no_run_yet_is_starting_never_done(app):
    """A green tick before the job has even reported in is the failure mode
    this whole polling design exists to avoid."""
    import dashboard.blueprints.ap as ap
    hist = mock.MagicMock()
    hist.get_run.return_value = None
    answers = {"FROM invoices": {"invoices": 0, "review": 0}, "FROM runs": None}
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "history", hist), \
         mock.patch.object(ap, "get_connection", lambda _m: _conn(answers)):
        r = app.test_client().get(
            "/api/ap/fetch-mail/status?since_invoice_id=10&since_run_id=20")
    assert r.get_json()["state"] == "starting"


def test_review_documents_are_not_counted_as_invoices(app):
    """Found by the FIRST live production fetch (run 1428, 2026-09-01).

    It pulled three of our own outbound PPA invoices, which step 1 correctly
    classified as AR and routed to _Review — and ZERO payable invoices. A single
    total reported "3 new invoices" to an operator who had nothing to approve.
    The two outcomes are counted separately and worded separately.
    """
    import dashboard.blueprints.ap as ap
    seen = []

    def _capture(_module):
        conn = mock.MagicMock()

        def execute(sql, params=None):
            seen.append(" ".join(sql.split()))
            cur = mock.MagicMock()
            cur.fetchone.return_value = {"invoices": 0, "review": 3, "id": 1}
            return cur

        conn.execute.side_effect = execute
        ctx = mock.MagicMock()
        ctx.__enter__.return_value = conn
        ctx.__exit__.return_value = False
        return ctx

    hist = mock.MagicMock()
    hist.get_run.return_value = {"id": 1428, "status": "success", "returncode": 0,
                                 "headline": None, "stdout_tail": ""}
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "history", hist), \
         mock.patch.object(ap, "get_connection", _capture):
        r = app.test_client().get(
            "/api/ap/fetch-mail/status?since_invoice_id=208&since_run_id=1427&run_id=1428")
    body = r.get_json()
    assert body["new_invoices"] == 0, "a Review document is not a payable invoice"
    assert body["new_review"] == 3
    assert any("FILTER (WHERE status <> 'review')" in q
               for q in seen if "FROM invoices" in q)


@pytest.mark.parametrize("status,expected", [
    ("running", "running"), ("success", "done"),
    ("failure", "failed"), ("weird", "unknown"),
])
def test_run_status_maps_to_a_client_state(app, status, expected):
    import dashboard.blueprints.ap as ap
    hist = mock.MagicMock()
    hist.get_run.return_value = {"id": 5, "status": status, "returncode": 0,
                                 "headline": "h", "stdout_tail": "out"}
    answers = {"FROM invoices": {"invoices": 3, "review": 0}}
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "history", hist), \
         mock.patch.object(ap, "get_connection", lambda _m: _conn(answers)):
        r = app.test_client().get(
            "/api/ap/fetch-mail/status?since_invoice_id=1&since_run_id=1&run_id=5")
    body = r.get_json()
    assert body["state"] == expected
    assert body["new_invoices"] == 3 and body["new_review"] == 0
