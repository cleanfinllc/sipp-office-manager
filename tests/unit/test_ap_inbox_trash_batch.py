"""Part C — AP Inbox Triage "Trash All" is chunked, validated and pipeline-safe.

Three defects, all pinned here:
  * the route moved ANY path a caller sent — including filed invoices under
    Invoices/<vendor>/ — because nothing checked it was in the inbox;
  * Trash All moved a live pipeline row's PDF out of _Review, and the next
    Step 2 died on `File not found in Drive` (production runs #1895/#1896);
  * it was one HTTP request per file, strictly sequential, in the browser tab.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"
INBOX = "Invoices/Inbox"


@pytest.fixture()
def app():
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "ap-trash-test-secret"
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


class _Store:
    def __init__(self, fail=None):
        self.makedirs_calls = []
        self.moves = []
        self.fail = fail or {}

    def makedirs(self, path):
        self.makedirs_calls.append(path)

    def list_folders(self, path):
        return []   # every source in these tests is a file

    def move(self, src, dst):
        self.moves.append((src, dst))
        if src in self.fail:
            raise self.fail[src]
        return f"{dst}/{src.split('/')[-1]}"


class _Conn:
    """Returns canned rows for the pipeline lookup and records UPDATEs."""

    def __init__(self, rows=None):
        self.rows = rows or []
        self.updates = []

    def execute(self, sql, params=None):
        cur = mock.MagicMock()
        flat = " ".join(sql.split())
        if "FROM invoices" in flat:
            cur.fetchall.return_value = self.rows
        elif "UPDATE invoices" in flat:
            self.updates.append((flat, params))
        return cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass


def _wire(monkeypatch, store, conn):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import _common
    import dashboard.blueprints.ap as ap
    monkeypatch.setattr(_common, "get_or_default_store", lambda s=None: store)
    monkeypatch.setattr(ap, "get_connection", lambda _m: conn)
    monkeypatch.setattr(ap, "_get_ap_inbox_root", lambda: INBOX)
    return ap


def _batch(app, user, sources, *, store=None, conn=None, monkeypatch=None, running=None):
    """POST /api/ap/inbox-trash-batch with the store, DB and lock mocked."""
    store = store if store is not None else _Store()
    conn = conn if conn is not None else _Conn()
    ap = _wire(monkeypatch, store, conn)
    inval = mock.MagicMock()
    monkeypatch.setattr(ap, "_invalidate_triage_cache", inval)
    monkeypatch.setattr("core.auth.current_user", user)
    monkeypatch.setattr(ap, "_ap_fetch_running_run", lambda: running)
    r = app.test_client().post("/api/ap/inbox-trash-batch", json={"sources": sources})
    return r, store, conn, inval


def _rows(*pairs):
    """(path, id, status) triples -> rows for the pipeline lookup."""
    return [{"inbox_path": p, "id": i, "status": s} for p, i, s in pairs]


# ── Capability + input validation ────────────────────────────────────────────

def test_finance_may_trash_a_batch(app, monkeypatch):
    r, store, _, _ = _batch(app, _user(["finance"]),
                            [f"{INBOX}/Vendor/a.pdf"], monkeypatch=monkeypatch)
    assert r.status_code == 200
    assert store.moves == [(f"{INBOX}/Vendor/a.pdf", f"{INBOX}/_Trash")]


def test_analyst_may_not(app, monkeypatch):
    r, store, _, _ = _batch(app, _user(["analyst"]),
                            [f"{INBOX}/Vendor/a.pdf"], monkeypatch=monkeypatch)
    assert r.status_code == 403
    assert store.moves == []


def test_empty_list_is_400(app, monkeypatch):
    r, _, _, _ = _batch(app, _user(["finance"]), [], monkeypatch=monkeypatch)
    assert r.status_code == 400


def test_over_the_cap_is_400(app, monkeypatch):
    ap = _wire(monkeypatch, _Store(), _Conn())
    too_many = [f"{INBOX}/Vendor/{i}.pdf" for i in range(ap._AP_TRASH_MAX_BATCH + 1)]
    r, store, _, _ = _batch(app, _user(["finance"]), too_many, monkeypatch=monkeypatch)
    assert r.status_code == 400
    assert store.moves == []


# ── Path validation (the security fix) ───────────────────────────────────────

@pytest.mark.parametrize("bad", [
    "Invoices/Some Vendor/x.pdf",      # outside the inbox root
    f"{INBOX}/_Trash/already.pdf",     # already in _Trash
    f"{INBOX}/../secret.pdf",          # ..
    "/etc/passwd",                     # absolute
])
def test_a_path_outside_the_inbox_is_refused_and_never_moved(app, monkeypatch, bad):
    r, store, _, _ = _batch(app, _user(["finance"]), [bad], monkeypatch=monkeypatch)
    body = r.get_json()
    assert r.status_code == 200 and body["failed"] == 1
    assert body["results"][0]["ok"] is False
    assert store.moves == [], "an invalid path must never reach store.move"


def test_one_bad_path_does_not_stop_the_rest(app, monkeypatch):
    good = f"{INBOX}/Vendor/ok.pdf"
    r, store, _, _ = _batch(app, _user(["finance"]),
                            ["/etc/passwd", good], monkeypatch=monkeypatch)
    body = r.get_json()
    assert body["results"][0]["ok"] is False
    assert body["results"][1]["ok"] is True
    assert store.moves == [(good, f"{INBOX}/_Trash")]


# ── Missing file / partial failure / batching ────────────────────────────────

def test_a_missing_file_is_already_gone_not_a_failure(app, monkeypatch):
    gone = f"{INBOX}/Vendor/gone.pdf"
    store = _Store(fail={gone: FileNotFoundError("File not found in Drive")})
    r, _, _, _ = _batch(app, _user(["finance"]), [gone], store=store, monkeypatch=monkeypatch)
    body = r.get_json()
    assert body["results"][0]["ok"] is True
    assert body["results"][0]["already_gone"] is True


def test_other_exceptions_fail_only_that_item(app, monkeypatch):
    boom = f"{INBOX}/Vendor/boom.pdf"
    ok = f"{INBOX}/Vendor/ok.pdf"
    store = _Store(fail={boom: RuntimeError("drive 500")})
    r, _, _, _ = _batch(app, _user(["finance"]), [boom, ok], store=store, monkeypatch=monkeypatch)
    body = r.get_json()
    assert body["results"][0]["ok"] is False
    assert body["results"][1]["ok"] is True, "the next item must still be attempted"


def test_makedirs_is_called_once_and_cache_invalidated_once(app, monkeypatch):
    paths = [f"{INBOX}/Vendor/{i}.pdf" for i in range(5)]
    r, store, _, inval = _batch(app, _user(["finance"]), paths, monkeypatch=monkeypatch)
    assert store.makedirs_calls == [f"{INBOX}/_Trash"], "one store, one makedirs"
    assert inval.call_count == 1


# ── The live-pipeline guard (the #1895 data-loss fix) ────────────────────────

@pytest.mark.parametrize("status", ["fetched", "error", "parsed", "pending_approval", "approved"])
def test_a_live_pipeline_pdf_is_refused(app, monkeypatch, status):
    p = f"{INBOX}/_Review/live.pdf"
    conn = _Conn(_rows((p, 1895, status)))
    r, store, _, _ = _batch(app, _user(["finance"]), [p], conn=conn, monkeypatch=monkeypatch)
    body = r.get_json()
    assert body["results"][0]["ok"] is False
    assert "live AP invoice #1895" in body["results"][0]["error"]
    assert store.moves == [], "a live pipeline PDF must never be moved"


def test_a_review_row_is_trashed_and_dismissed(app, monkeypatch):
    p = f"{INBOX}/_Review/notice.pdf"
    conn = _Conn(_rows((p, 42, "review")))
    r, store, conn, _ = _batch(app, _user(["finance"]), [p], conn=conn, monkeypatch=monkeypatch)
    assert r.get_json()["results"][0]["ok"] is True
    assert store.moves == [(p, f"{INBOX}/_Trash")]
    assert conn.updates, "a trashed review row must be dismissed"
    sql, params = conn.updates[0]
    assert "status='dismissed'" in sql
    assert "error_message" not in sql, (
        "error_message carries the classification rationale; the other two "
        "dismissed writers NULLing it is a documented defect, do not copy it"
    )
    assert params[0] == [42]


@pytest.mark.parametrize("status", ["dismissed", "unrouted", "filed"])
def test_a_terminal_row_may_be_trashed(app, monkeypatch, status):
    p = f"{INBOX}/Vendor/old.pdf"
    conn = _Conn(_rows((p, 7, status)))
    r, store, conn, _ = _batch(app, _user(["finance"]), [p], conn=conn, monkeypatch=monkeypatch)
    assert r.get_json()["results"][0]["ok"] is True
    assert store.moves == [(p, f"{INBOX}/_Trash")]
    assert conn.updates == []


def test_no_row_means_it_may_be_trashed(app, monkeypatch):
    p = f"{INBOX}/Vendor/untracked.pdf"
    r, store, _, _ = _batch(app, _user(["finance"]), [p], monkeypatch=monkeypatch)
    assert r.get_json()["results"][0]["ok"] is True
    assert store.moves == [(p, f"{INBOX}/_Trash")]


# ── The run lock (Part C item 7) ─────────────────────────────────────────────

def test_a_live_run_blocks_the_batch(app, monkeypatch):
    running = {"id": 1895, "status": "running",
               "started_at": (datetime.now() - timedelta(minutes=2)).isoformat()}
    r, store, _, _ = _batch(app, _user(["admin"]), [f"{INBOX}/Vendor/a.pdf"],
                            running=running, monkeypatch=monkeypatch)
    assert r.status_code == 409
    assert store.moves == []


def test_a_live_run_blocks_move_delete_rescan_and_single_trash(app, monkeypatch):
    import dashboard.blueprints.ap as ap
    running = {"id": 5, "status": "running", "started_at": datetime.now().isoformat()}
    monkeypatch.setattr("core.auth.current_user", _user(["admin"]))
    monkeypatch.setattr(ap, "_ap_fetch_running_run", lambda: running)
    c = app.test_client()
    assert c.post("/api/ap/inbox-move",
                  json={"source": f"{INBOX}/V/a.pdf", "dest_folder": f"{INBOX}/V"}).status_code == 409
    assert c.post("/api/ap/inbox-trash", json={"source": f"{INBOX}/V/a.pdf"}).status_code == 409
    assert c.post("/api/ap/inbox-rescan", json={"path": f"{INBOX}/V/a.pdf"}).status_code == 409
    assert c.delete("/api/ap/invoice/1").status_code == 409


# ── Traversal on the sibling routes (H3) ─────────────────────────────────────

def test_rename_folder_rejects_a_traversal_name(app, monkeypatch):
    import dashboard.blueprints.ap as ap
    monkeypatch.setattr("core.auth.current_user", _user(["admin"]))
    monkeypatch.setattr(ap, "_ap_fetch_running_run", lambda: None)
    r = app.test_client().post("/api/ap/inbox-rename-folder",
                               json={"old_name": "../../etc", "new_name": "Vendor"})
    assert r.status_code == 400


def test_move_rejects_a_source_outside_the_inbox(app, monkeypatch):
    import dashboard.blueprints.ap as ap
    monkeypatch.setattr("core.auth.current_user", _user(["admin"]))
    monkeypatch.setattr(ap, "_ap_fetch_running_run", lambda: None)
    monkeypatch.setattr(ap, "_get_ap_inbox_root", lambda: INBOX)
    r = app.test_client().post("/api/ap/inbox-move",
                               json={"source": "Invoices/Some Vendor/x.pdf",
                                     "dest_folder": f"{INBOX}/V"})
    assert r.status_code == 400


# ── The inbox root comes from the config resolver (Part C item 4) ────────────

def test_get_ap_inbox_root_resolves_through_module_config_path(tmp_path, monkeypatch):
    import dashboard.state as state
    cfg = tmp_path / "ap-config.json"
    cfg.write_text(json.dumps({"paths": {"inbox_folder": "Custom/Inbox"}}))
    monkeypatch.setattr("core.config_loader.module_config_path", lambda module, name: cfg)
    assert state._get_ap_inbox_root() == "Custom/Inbox"


def test_get_ap_inbox_root_falls_back_when_config_is_missing(tmp_path, monkeypatch):
    import dashboard.state as state
    monkeypatch.setattr("core.config_loader.module_config_path",
                        lambda module, name: tmp_path / "nope.json")
    assert state._get_ap_inbox_root() == "Invoices/Inbox"


