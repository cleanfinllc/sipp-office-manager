"""AP dashboard + filing edges (WS8 items 5 (step 4), 6, 8, 10 migration).

* a moved / renamed / promoted file keeps `invoices.inbox_path` pointing at it;
* re-importing a revised bill clears `historical`, `paid_at`, `filed_path`,
  `filed_at` so it is not landed `paid` / "already filed" again;
* step 4 never auto-creates a vendor folder from an unknown or address-shaped
  name;
* the email_received_at migration rewrites RFC-2822 rows and never fails.
"""
from __future__ import annotations

import importlib.util
import os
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


# ── relocate_inbox_file ──────────────────────────────────────────────────────

class _Store:
    def __init__(self):
        self.moves = []

    def makedirs(self, p):
        pass

    def move(self, src, dst):
        self.moves.append((src, dst))
        return f"{dst}/{src.split('/')[-1]}"

    def list_files(self, p):
        return [f"{p}/a.pdf", {"path": f"{p}/b.pdf"}]


class _Conn:
    def __init__(self, existing=None):
        self.updates = []
        self.existing = existing

    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        cur = mock.MagicMock()
        if flat.startswith("UPDATE invoices"):
            self.updates.append((flat, params))
        elif flat.startswith("SELECT id, status FROM invoices WHERE inbox_path"):
            cur.fetchone.return_value = self.existing
        return cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_relocate_moves_the_file_and_repoints_the_row():
    store, conn = _Store(), _Conn()
    new = _common.relocate_inbox_file(conn, store, f"{INBOX}/_Review/a.pdf", f"{INBOX}/Acme")
    assert new == f"{INBOX}/Acme/a.pdf"
    sql, params = conn.updates[0]
    assert "SET inbox_path" in sql and params == (new, f"{INBOX}/_Review/a.pdf")


def test_relocate_falls_back_when_the_store_returns_nothing():
    class S(_Store):
        def move(self, src, dst):
            return None
    conn = _Conn()
    assert _common.relocate_inbox_file(conn, S(), "x/y/a.pdf", "x/z") == "x/z/a.pdf"


# ── routes ───────────────────────────────────────────────────────────────────

@pytest.fixture()
def app():
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "ap-edges-test-secret"
    application.register_blueprint(ap_bp)
    return application


@pytest.fixture(autouse=True)
def _auth_on():
    prev = os.environ.get("DASHBOARD_REQUIRE_AUTH")
    os.environ["DASHBOARD_REQUIRE_AUTH"] = "1"
    yield
    if prev is None:
        os.environ.pop("DASHBOARD_REQUIRE_AUTH", None)
    else:
        os.environ["DASHBOARD_REQUIRE_AUTH"] = prev


def _user():
    u = mock.Mock()
    u.is_authenticated = True
    u.is_platform_admin = True
    u.roles = frozenset({"admin"})
    u.email = "someone@example.com"
    u.has_role.side_effect = lambda *r, portfolio=None: True
    u.entitled_portfolios.return_value = None
    return u


def _wire(monkeypatch, store, conn):
    import dashboard.blueprints.ap as ap
    monkeypatch.setattr(_common, "get_or_default_store", lambda s=None: store)
    monkeypatch.setattr(ap, "get_connection", lambda _m: conn)
    monkeypatch.setattr(ap, "_get_ap_inbox_root", lambda: INBOX)
    monkeypatch.setattr(ap, "_invalidate_triage_cache", mock.MagicMock())
    monkeypatch.setattr(ap, "_ap_fetch_running_run", lambda: None)
    monkeypatch.setattr("core.auth.current_user", _user())
    return ap


def test_inbox_move_repoints_inbox_path(app, monkeypatch):
    store, conn = _Store(), _Conn()
    _wire(monkeypatch, store, conn)
    r = app.test_client().post("/api/ap/inbox-move", json={
        "source": f"{INBOX}/_Review/a.pdf", "dest_folder": f"{INBOX}/Acme"})
    assert r.status_code == 200, r.get_json()
    repoint = [u for u in conn.updates if "SET inbox_path" in u[0]]
    assert repoint and repoint[0][1] == (f"{INBOX}/Acme/a.pdf", f"{INBOX}/_Review/a.pdf")


def test_folder_rename_repoints_every_moved_file(app, monkeypatch):
    store, conn = _Store(), _Conn()
    _wire(monkeypatch, store, conn)
    r = app.test_client().post("/api/ap/inbox-rename-folder",
                               json={"old_name": "Acme Solr", "new_name": "Acme Solar"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["moved_files"] == 2
    repoint = sorted(p for s, p in (u for u in conn.updates if "SET inbox_path" in u[0]))
    assert repoint == [(f"{INBOX}/Acme Solar/a.pdf", f"{INBOX}/Acme Solr/a.pdf"),
                       (f"{INBOX}/Acme Solar/b.pdf", f"{INBOX}/Acme Solr/b.pdf")]


class _PromoteConn(_Conn):
    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        cur = mock.MagicMock()
        if "FROM invoices WHERE id=? AND status='review'" in flat:
            cur.fetchone.return_value = {"id": 5, "status": "review",
                                         "inbox_path": f"{INBOX}/_Review/a.pdf",
                                         "vendor_name": "Acme Pest", "email_sender": "x@y.example",
                                         "attachment_filename": "a.pdf"}
        elif "attachment_filename = %s" in flat:
            cur.fetchone.return_value = None
        elif flat.startswith("UPDATE invoices"):
            self.updates.append((flat, params))
        return cur


def test_promote_repoints_the_path_and_overrides_a_duplicate_flag(app, monkeypatch):
    store, conn = _Store(), _PromoteConn()
    _wire(monkeypatch, store, conn)
    r = app.test_client().post("/api/ap/review-reclassify",
                               json={"invoice_id": 5, "action": "promote"})
    assert r.status_code == 200, r.get_json()
    sqls = [u[0] for u in conn.updates]
    assert any("SET inbox_path" in s for s in sqls), "relocate_inbox_file must repoint the row"
    final = [s for s in sqls if "status='fetched'" in s][0]
    assert "duplicate_ok" in final, "a person's promote overrides step 2's duplicate verdict"


# ── item 8: re-import with overwrite ─────────────────────────────────────────

def test_reimport_overwrite_clears_historical_paid_and_filed_fields(app, monkeypatch):
    store = _Store()
    conn = _Conn(existing={"id": 9, "status": "paid"})
    _wire(monkeypatch, store, conn)
    path = f"{INBOX}/Acme/revised.pdf"
    r = app.test_client().post("/api/ap/inbox-import", json={"paths": [path], "overwrite": True})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["reimported"] == 1
    sql = [u[0] for u in conn.updates][0]
    for fragment in ("historical=FALSE", "paid_at=NULL", "filed_path=NULL", "filed_at=NULL",
                     "status='fetched'", "content_sha256=NULL"):
        assert fragment in sql, fragment


def test_reimport_without_overwrite_leaves_a_terminal_row_alone(app, monkeypatch):
    conn = _Conn(existing={"id": 9, "status": "paid"})
    _wire(monkeypatch, _Store(), conn)
    r = app.test_client().post("/api/ap/inbox-import", json={"paths": [f"{INBOX}/A/x.pdf"]})
    assert r.get_json()["skipped"] == 1 and not conn.updates


# ── item 5 (step 4): level 5 ─────────────────────────────────────────────────

@pytest.fixture(scope="module")
def step4():
    spec = importlib.util.spec_from_file_location("ap_step4_edges", AP / "step4_file.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ap_step4_edges"] = mod
    spec.loader.exec_module(mod)
    return mod


def _resolve(step4, monkeypatch, vendor, *, folders=("Acme Solar",), vendor_map=None):
    monkeypatch.setattr(step4, "list_invoices_folders", lambda root, store=None: list(folders))
    monkeypatch.setattr(step4, "resolve_folder_with_llm",
                        lambda *a, **k: (None, 0.0, "no match"))
    row = {"vendor_name": vendor, "vendor_folder": None, "vendor_match_score": 0}
    return step4.resolve_destination_folder(row, vendor_map or {}, "Invoices", {}, None, store=None)


def test_address_shaped_vendor_goes_to_unrouted_not_a_new_folder(step4, monkeypatch):
    folder, why = _resolve(step4, monkeypatch, "4417 Fairhaven Street Suite 3")
    assert folder == "_Unrouted", (folder, why)


def test_unknown_but_clean_vendor_is_no_longer_auto_created(step4, monkeypatch):
    folder, why = _resolve(step4, monkeypatch, "Brand New Vendor LLC")
    assert folder == "_Unrouted" and "vendor-map" in why


def test_known_vendor_resolves_to_its_existing_folder(step4, monkeypatch):
    folder, _ = _resolve(step4, monkeypatch, "ACME SOLAR, LLC")
    assert folder == "Acme Solar", "normalised match, never a second near-duplicate folder"


def test_vendor_map_value_counts_as_known(step4, monkeypatch):
    folder, _ = _resolve(step4, monkeypatch, "Sunward Solar Inc", folders=(),
                         vendor_map={"some other key": "Sunward Solar"})
    assert folder == "Sunward Solar"


# ── item 10: the migration ───────────────────────────────────────────────────

@pytest.fixture(scope="module")
def mig():
    spec = importlib.util.spec_from_file_location(
        "ap_mig_0005", ROOT / "migrations" / "ap_db" / "versions" / "0005_intake_dedup_and_iso_dates.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Bind:
    def __init__(self, rows):
        self.rows = rows
        self.updated = {}

    def execute(self, stmt, params=None):
        if params is None:
            return mock.Mock(fetchall=lambda: self.rows)
        self.updated[params["i"]] = params["v"]


def test_migration_rewrites_rfc2822_and_nulls_garbage_without_failing(mig):
    rows = [(1, "Mon, 30 Mar 2026 18:42:33 -0700"),
            (2, "Tue, 31 Mar 2026 09:00:00 GMT"),
            (3, "not a date at all"),
            (4, "   ")]
    bind = _Bind(rows)
    assert mig.normalise_received_at(bind) == 4
    assert bind.updated[1] == "2026-03-31T01:42:33+00:00"
    assert bind.updated[2] == "2026-03-31T09:00:00+00:00"
    assert bind.updated[3] is None and bind.updated[4] is None


def test_migration_chain_and_schema_agree(mig):
    assert mig.revision == "0005_intake_dedup_and_iso_dates" and len(mig.revision) <= 32
    assert mig.down_revision == "0004_historical_paid"
    ddl = (ROOT / "db" / "schema_postgres.sql").read_text()
    assert "content_sha256       TEXT" in ddl and "intake_note          TEXT" in ddl
    assert "idx_invoices_content_sha256" in ddl
    split = (ROOT / "db" / "schema" / "schema_ap_db.sql").read_text()
    assert "content_sha256" in split and "intake_note" in split
    assert "ADD COLUMN IF NOT EXISTS content_sha256 TEXT" in mig._SQL


def test_the_write_path_and_the_migration_normalise_identically(mig):
    for raw in ("Mon, 30 Mar 2026 18:42:33 -0700", "2026-03-31T01:42:33Z", "junk"):
        assert mig.to_iso(raw) == _common.normalize_received_at(raw)
