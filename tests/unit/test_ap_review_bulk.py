"""The Review Queue's bulk bar: POST /api/ap/review-bulk.

Added 2026-12-11, when the queue held 213 rows that were almost all intake
noise. What this pins:

* every row goes through the same helper as the per-row buttons, so the
  duplicate guard and the PDF move apply in bulk too;
* each row commits on its own — one refused, vanished or crashing row never
  undoes the rows before it, and is reported, never counted as done;
* the batch is bounded and refused (not truncated) past the bound;
* ids are validated the way /api/ap/parse validates them (JSON `true` is not
  invoice 1);
* dismiss keeps the classifier's reason (`error_message`) on the row.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[2]
AP = ROOT / "modules" / "ap-checker" / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(AP))

import _common  # noqa: E402

INBOX = "Invoices/Inbox"


class _Store:
    def __init__(self):
        self.moves = []

    def makedirs(self, p):
        pass

    def move(self, src, dst):
        self.moves.append((src, dst))
        return f"{dst}/{src.split('/')[-1]}"


class _ReviewConn:
    """Rows keyed by id. Records UPDATEs and whether each was committed."""

    def __init__(self, rows: dict[int, dict], dup_for: set[str] = frozenset(),
                 explode_on: set[int] = frozenset()):
        self.rows = rows
        self.dup_for = set(dup_for)
        self.explode_on = set(explode_on)
        self.pending: list[tuple[str, tuple]] = []
        self.committed: list[tuple[str, tuple]] = []
        self.rollbacks = 0
        self.closed = False

    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        cur = mock.MagicMock()
        if "FROM invoices WHERE id=? AND status='review'" in flat:
            rid = params[0]
            if rid in self.explode_on:
                raise RuntimeError("statement timeout")
            row = self.rows.get(rid)
            cur.fetchone.return_value = dict(row) if row and row["status"] == "review" else None
        elif "WHERE attachment_filename = %s" in flat:
            fname = params[0]
            cur.fetchone.return_value = (
                {"id": 999, "status": "fetched", "gmail_message_id": "m-dup"}
                if fname in self.dup_for else None)
        elif flat.startswith("UPDATE invoices"):
            self.pending.append((flat, params))
        return cur

    def commit(self):
        self.committed.extend(self.pending)
        self.pending = []

    def rollback(self):
        self.pending = []
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _row(i, fname=None):
    return {"id": i, "status": "review", "inbox_path": f"{INBOX}/_Review/{fname or f'{i}.pdf'}",
            "vendor_name": "Acme Pest", "email_sender": "x@acmepest.example",
            "attachment_filename": fname or f"{i}.pdf"}


def _user():
    u = mock.Mock()
    u.is_authenticated = True
    u.is_platform_admin = True
    u.roles = frozenset({"admin"})
    u.email = "someone@example.com"
    u.has_role.side_effect = lambda *r, portfolio=None: True
    u.entitled_portfolios.return_value = None
    return u


@pytest.fixture()
def app():
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "ap-review-bulk-test-secret"
    application.register_blueprint(ap_bp)
    return application


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch):
    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")


@pytest.fixture()
def wire(monkeypatch):
    def _wire(conn, store=None):
        import dashboard.blueprints.ap as ap
        store = store or _Store()
        monkeypatch.setattr(_common, "get_or_default_store", lambda s=None: store)
        monkeypatch.setattr(ap, "get_connection", lambda _m: conn)
        monkeypatch.setattr(ap, "_get_ap_inbox_root", lambda: INBOX)
        monkeypatch.setattr(ap, "_invalidate_triage_cache", mock.MagicMock())
        audit = mock.MagicMock()
        monkeypatch.setattr(ap, "write_audit_event", audit)
        monkeypatch.setattr("core.auth.current_user", _user())
        return store, audit
    return _wire


def _post(app, body):
    return app.test_client().post("/api/ap/review-bulk", json=body)


def test_bulk_dismiss_commits_each_row_and_keeps_the_reason(app, wire):
    conn = _ReviewConn({i: _row(i) for i in (1, 2, 3)})
    _store, audit = wire(conn)
    r = _post(app, {"invoice_ids": [1, 2, 3], "action": "dismiss"})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["done"] == 3 and body["failed"] == 0
    assert [x["outcome"] for x in body["results"]] == ["dismissed"] * 3
    dismissed = [p[0] for s, p in conn.committed if "status='dismissed'" in s]
    assert dismissed == [1, 2, 3]
    for sql, _p in conn.committed:
        assert "error_message" not in sql, "dismiss must keep the classifier's reason"
    assert conn.closed
    audit.assert_called_once()
    assert audit.call_args.kwargs["detail"]["done"] == [1, 2, 3]


def test_one_bad_row_does_not_undo_the_others(app, wire):
    conn = _ReviewConn({1: _row(1), 3: _row(3)}, explode_on={2})
    wire(conn)
    r = _post(app, {"invoice_ids": [1, 2, 3, 4], "action": "dismiss"})
    body = r.get_json()
    outcomes = {x["id"]: x["outcome"] for x in body["results"]}
    assert outcomes == {1: "dismissed", 2: "error", 3: "dismissed", 4: "not_in_review"}
    assert body["done"] == 2 and body["failed"] == 2
    assert [p[0] for s, p in conn.committed] == [1, 3]


def test_bulk_promote_uses_the_duplicate_guard_and_moves_the_pdf(app, wire):
    conn = _ReviewConn({1: _row(1, "a.pdf"), 2: _row(2, "dup.pdf")}, dup_for={"dup.pdf"})
    store, _audit = wire(conn)
    r = _post(app, {"invoice_ids": [1, 2], "action": "promote"})
    body = r.get_json()
    outcomes = {x["id"]: x["outcome"] for x in body["results"]}
    assert outcomes == {1: "fetched", 2: "refused"}
    assert "not promoting a duplicate" in body["results"][1]["error"]
    assert store.moves == [(f"{INBOX}/_Review/a.pdf", f"{INBOX}/Acme Pest")]
    promoted = [s for s, _p in conn.committed if "status='fetched'" in s]
    assert len(promoted) == 1


@pytest.mark.parametrize("action,limit", [("promote", 10), ("dismiss", 100)])
def test_batch_over_the_bound_is_refused_not_truncated(app, wire, action, limit):
    conn = _ReviewConn({})
    wire(conn)
    r = _post(app, {"invoice_ids": list(range(1, limit + 2)), "action": action})
    assert r.status_code == 400
    assert not conn.committed and not conn.pending


@pytest.mark.parametrize("ids", [[], [True], [1.5], [-1], [0], ["abc"], "1,2", None])
def test_invalid_ids_are_refused(app, wire, ids):
    wire(_ReviewConn({}))
    r = _post(app, {"invoice_ids": ids, "action": "dismiss"})
    assert r.status_code == 400


def test_unknown_action_is_refused(app, wire):
    wire(_ReviewConn({1: _row(1)}))
    assert _post(app, {"invoice_ids": [1], "action": "delete"}).status_code == 400


def test_decimal_string_ids_are_accepted_and_deduplicated(app, wire):
    conn = _ReviewConn({7: _row(7)})
    wire(conn)
    body = _post(app, {"invoice_ids": ["7", 7], "action": "dismiss"}).get_json()
    assert [x["id"] for x in body["results"]] == [7]


def test_single_row_dismiss_also_keeps_the_reason(app, wire):
    conn = _ReviewConn({5: _row(5)})
    wire(conn)
    r = app.test_client().post("/api/ap/review-reclassify",
                               json={"invoice_id": 5, "action": "dismiss"})
    assert r.status_code == 200, r.get_json()
    (sql, _p), = conn.committed
    assert "status='dismissed'" in sql and "error_message" not in sql


def test_client_batch_sizes_match_the_server():
    """The page chunks to the same numbers the route enforces."""
    import re
    from dashboard.blueprints.ap import _AP_REVIEW_MAX_BATCH
    tpl = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    m = re.search(r"const AP_REVIEW_BATCH = \{promote: (\d+), dismiss: (\d+)\};", tpl)
    assert m, "AP_REVIEW_BATCH not found in the template"
    assert {"promote": int(m.group(1)), "dismiss": int(m.group(2))} == _AP_REVIEW_MAX_BATCH
