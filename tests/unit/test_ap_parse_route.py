"""The AP "Parse now" route: status-gated, run-locked, honestly timed.

`POST /api/ap/parse` runs `step2_parse.py --invoice-id N` synchronously in the
dashboard container (measured 8.8-12.4 s in production, 2026-10-13). It is the
same route AP Inbox Triage's ▶ Parse uses, now also driven by the AP Invoices
▶ Parse now button.

Three properties are load-bearing:

  * the STATUS GATE — `parse_invoices(invoice_id=N)` selects the row regardless
    of status, so without a gate a stray call re-parses a `pending_approval` row
    and overwrites the fields a human already checked;
  * the RUN LOCK — a full run's Step 2 parses the same `fetched` rows, so a
    manual parse racing it is duplicate Gemini calls on the same row;
  * the TIMEOUT is bounded below the 30 s load balancer so the browser is told
    the truth instead of getting a 504 while the request runs on unwatched.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta
from unittest import mock

import pytest
from flask import Flask


@pytest.fixture()
def app():
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "ap-parse-test-secret"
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


class _CtxConn:
    """A fake connection usable both as `with get_connection(...) as conn` and
    directly (`conn = get_connection(...); conn.execute(...)`). Returns canned
    rows in call order — the gate read first, then the post-parse read."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))
        cur = mock.MagicMock()
        cur.fetchone.return_value = self.responses.pop(0) if self.responses else None
        return cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass


_POST_ROW = {
    "status": "pending_approval", "vendor_name": "Panel Polishers",
    "amount_due": 2400.0, "due_date": "2026-11-01", "billed_to_llc": "OM - Pine Hollow",
    "invoice_number": "1103", "description": "monthly O&M", "error_message": None,
}


def _post(app, user, *, invoice_id=231, gate_status="fetched", running=None,
          run_side_effect=None, post_row=_POST_ROW):
    """POST /api/ap/parse with the DB, subprocess and lock mocked."""
    import dashboard.blueprints.ap as ap
    conn = _CtxConn([{"status": gate_status} if gate_status else None, post_row])
    inval = mock.MagicMock()
    if run_side_effect is not None:
        run = mock.Mock(side_effect=run_side_effect)
    else:
        run = mock.Mock(return_value=mock.Mock(stdout="parsed ok", stderr=""))
    with mock.patch("core.auth.current_user", user), \
         mock.patch.object(ap, "_ap_fetch_running_run", lambda: running), \
         mock.patch.object(ap, "get_connection", lambda _m: conn), \
         mock.patch.object(ap, "subprocess",
                           mock.Mock(run=run, TimeoutExpired=subprocess.TimeoutExpired)), \
         mock.patch.object(ap, "_invalidate_triage_cache", inval):
        body = {} if invoice_id is None else {"invoice_id": invoice_id}
        r = app.test_client().post("/api/ap/parse", json=body)
    return r, conn, inval, run


# ── Capability boundary ──────────────────────────────────────────────────────

def test_finance_may_parse(app):
    r, _, _, _ = _post(app, _user(["finance"]))
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert r.get_json()["status"] == "pending_approval"


def test_analyst_may_not(app):
    r, conn, _, run = _post(app, _user(["analyst"]))
    assert r.status_code == 403
    assert conn.calls == [], "a denied request must not touch the DB"
    assert run.call_count == 0, "a denied request must never run the parser"


# ── Input validation ─────────────────────────────────────────────────────────

def test_missing_id_is_400(app):
    r, _, _, _ = _post(app, _user(["finance"]), invoice_id=None)
    assert r.status_code == 400


def test_non_int_id_is_400(app):
    r, _, _, _ = _post(app, _user(["finance"]), invoice_id="abc")
    assert r.status_code == 400


def test_unknown_id_is_404(app):
    r, _, _, run = _post(app, _user(["finance"]), gate_status=None)
    assert r.status_code == 404
    assert run.call_count == 0


# ── The status gate (F4) ─────────────────────────────────────────────────────

@pytest.mark.parametrize("status", ["pending_approval", "approved", "filed", "review"])
def test_the_gate_refuses_a_row_a_human_has_already_checked(app, status):
    r, _, _, run = _post(app, _user(["finance"]), gate_status=status)
    assert r.status_code == 409
    assert r.get_json()["status"] == status
    assert run.call_count == 0, "must not re-parse a non-fetched row"


def test_the_gate_allows_error_rows(app):
    """`error` is what Retry leaves after a parse/fetch failure."""
    r, _, _, run = _post(app, _user(["finance"]), gate_status="error")
    assert r.status_code == 200 and run.call_count == 1


# ── The run lock ─────────────────────────────────────────────────────────────

def test_a_live_run_blocks_a_manual_parse(app):
    running = {"id": 1895, "status": "running",
               "started_at": (datetime.now() - timedelta(minutes=2)).isoformat()}
    r, _, _, run = _post(app, _user(["admin"]), running=running)
    assert r.status_code == 409
    assert r.get_json()["run_id"] == 1895
    assert run.call_count == 0


# ── The timeout tells the truth ──────────────────────────────────────────────

def test_a_timeout_leaves_the_row_queued_and_says_so(app):
    r, _, _, _ = _post(app, _user(["finance"]),
                       run_side_effect=subprocess.TimeoutExpired(cmd="step2", timeout=25))
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is False
    assert body["status"] == "fetched", "a killed parse leaves the row queued"
    assert "25" in body["error"], "the message must name the real bound"


# ── Cache invalidation ───────────────────────────────────────────────────────

def test_cache_is_invalidated_on_success(app):
    r, _, inval, _ = _post(app, _user(["finance"]))
    assert r.status_code == 200 and inval.call_count == 1


def test_cache_is_invalidated_when_the_row_lands_in_error(app):
    r, _, inval, _ = _post(app, _user(["finance"]),
                           post_row={**_POST_ROW, "status": "error",
                                     "error_message": "Parse failed: boom"})
    assert r.status_code == 200 and r.get_json()["ok"] is False
    assert inval.call_count == 1

