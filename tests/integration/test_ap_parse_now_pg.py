"""PR #173 against a REAL Postgres — what the mocks in tests/unit cannot show.

docs/internal/CLINE_PROMPT_TEST_AP_PARSE_NOW.md §6 / §8.4 / §8.9 / §8.10:

  * `WHERE inbox_path = ANY(?)` and `WHERE id = ANY(?)` with a Python list
    through CompatibleConnection (psycopg2 array adaptation) — if this does not
    adapt, Trash All is broken in production;
  * a `review` row trashed by the batch is `dismissed` with its
    `error_message` PRESERVED;
  * Step 2's per-row isolation on a real transaction;
  * the parse status gate and the 20-minute run lock on real rows;
  * the admin+finance / analyst-403 boundary on every new or changed route.

Every row this file inserts carries a unique marker and is deleted afterwards.
Needs the ap and office_manager databases (local test stack).
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"
INBOX = "Invoices/Inbox"


def _db_reason() -> str:
    try:
        from db.connection import get_connection
        with get_connection("ap") as c:
            c.execute("SELECT 1 FROM invoices LIMIT 1")
        with get_connection("office_manager") as c:
            c.execute("SELECT 1 FROM runs LIMIT 1")
        return ""
    except Exception as exc:  # pragma: no cover - environment gate
        return f"ap/office_manager databases unreachable: {exc}"


pytestmark = pytest.mark.skipif(bool(_db_reason()), reason=_db_reason() or "n/a")


@pytest.fixture()
def marker():
    return f"prtest-{uuid.uuid4().hex[:10]}"


@pytest.fixture()
def rows(marker):
    """Insert invoice rows; delete everything carrying the marker afterwards."""
    from db.connection import get_connection
    made = []

    def make(status, name, error_message=None):
        path = f"{INBOX}/_Review/{marker}-{name}.pdf"
        with get_connection("ap") as c:
            rid = c.execute(
                "INSERT INTO invoices (gmail_message_id, attachment_filename, inbox_path, "
                "status, error_message, vendor_name) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
                (f"{marker}-{name}", f"{name}.pdf", path, status, error_message, "Orig Vendor"),
            ).fetchone()["id"]
        made.append(rid)
        return rid, path

    yield make
    with get_connection("ap") as c:
        c.execute("DELETE FROM invoices WHERE gmail_message_id LIKE ?", (f"{marker}-%",))


def _row(rid):
    from db.connection import get_connection
    with get_connection("ap") as c:
        return dict(c.execute("SELECT * FROM invoices WHERE id = ?", (rid,)).fetchone())


@pytest.fixture()
def running_run(marker):
    """Insert an ap_checker `running` row with a chosen age; cleaned up after."""
    from db.connection import get_connection
    ids = []

    def make(age_minutes):
        started = (datetime.now() - timedelta(minutes=age_minutes)).isoformat()
        with get_connection("office_manager") as c:
            rid = c.execute(
                "INSERT INTO runs (agent_key, agent_name, started_at, status, intent) "
                "VALUES ('ap_checker', 'AP Checker', ?, 'running', ?) RETURNING id",
                (started, marker),
            ).fetchone()["id"]
        ids.append(rid)
        return rid

    yield make
    with get_connection("office_manager") as c:
        c.execute("DELETE FROM runs WHERE intent = ?", (marker,))


class _Store:
    def __init__(self):
        self.moves = []

    def makedirs(self, path):
        pass

    def list_folders(self, path):
        return []   # every source here is a file

    def move(self, src, dst):
        self.moves.append(src)
        return f"{dst}/{src.rsplit('/', 1)[-1]}"


# ── §6.1 / §8.4 / §8.9 — array adaptation and the review dismissal ───────────

def test_trash_batch_any_list_adapts_and_dismisses_review_rows(monkeypatch, rows):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import _common
    import dashboard.blueprints.ap as ap
    store = _Store()
    monkeypatch.setattr(_common, "get_or_default_store", lambda s=None: store)

    r_review, p_review = rows("review", "a", error_message="Gemini: payment notice, not a bill")
    r_unrouted, p_unrouted = rows("unrouted", "b")
    r_live, p_live = rows("fetched", "c")

    results = ap._ap_trash_batch([p_review, p_unrouted, p_live], INBOX)

    assert [r["ok"] for r in results] == [True, True, False], results
    assert f"#{r_live} (fetched)" in results[2]["error"], (
        "the live row was not found by `inbox_path = ANY(?)` — array adaptation "
        "failed and the guard would let a pipeline PDF be trashed")
    assert store.moves == [p_review, p_unrouted]

    review = _row(r_review)
    assert review["status"] == "dismissed", "`id = ANY(?)` did not adapt on Postgres"
    assert review["error_message"] == "Gemini: payment notice, not a bill", (
        "the trash dismissal must PRESERVE the classification rationale")
    assert _row(r_unrouted)["status"] == "unrouted"
    assert _row(r_live)["status"] == "fetched"


# ── §8.10 / §5 — Step 2 isolation on a REAL transaction ──────────────────────

@pytest.fixture()
def step2():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("step2_pg", SCRIPTS / "step2_parse.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(SCRIPTS))


class _PathStore:
    def __init__(self, missing=()):
        self.missing = set(missing)

    def download_to_temp(self, path):
        if path in self.missing:
            raise FileNotFoundError(f"File not found in Drive: {path}")
        return Path("/nonexistent-tmp") / Path(path).name


def _run_step2(step2, monkeypatch, ids, *, missing=(), llm=None, sabotage=None):
    """Run parse_invoices once per id-set on the REAL connection.

    `sabotage(conn)` may wrap the connection to inject a server-side failure.
    """
    from db.connection import get_connection
    monkeypatch.setattr(step2, "extract_pdf_text", lambda p, max_pages=10: "TEXT")
    # Each row is a different invoice. One fixed number for all of them made
    # the second good row a genuine duplicate (vendor + number + amount), which
    # Step 2 correctly sends to review — the fixture, not the code, was wrong.
    numbers = iter(range(1, 10_000))
    monkeypatch.setattr(step2, "call_llm", llm or (lambda config, text: {
        "vendor_name": "Parsed Vendor", "amount_due": 12.5,
        "invoice_number": f"N{next(numbers)}"}))
    monkeypatch.setattr(step2, "get_or_default_store", lambda s=None: _PathStore(missing))

    def open_db(config=None):
        conn = get_connection("ap")
        # Restrict the run to OUR rows: the module selects every fetched row.
        real_execute = conn.execute

        def execute(sql, params=None):
            if sql.strip() == "SELECT * FROM invoices WHERE status = 'fetched'":
                ph = ",".join("?" * len(ids))
                return real_execute(
                    f"SELECT * FROM invoices WHERE status = 'fetched' AND id IN ({ph}) ORDER BY id",
                    tuple(ids))
            return real_execute(sql, params)
        conn.execute = execute
        if sabotage:
            sabotage(conn)
        return conn, None, None
    monkeypatch.setattr(step2, "open_db", open_db)
    try:
        return step2.parse_invoices({"llcs": []}), None
    except Exception as exc:  # noqa: BLE001 - the escape IS the finding
        return None, exc


@pytest.mark.parametrize("bad_position", [0, 1, 2])
def test_missing_pdf_anywhere_keeps_the_good_rows(step2, monkeypatch, rows, bad_position):
    made = [rows("fetched", f"r{i}") for i in range(3)]
    ids = [rid for rid, _ in made]
    bad_id, bad_path = made[bad_position]
    n, exc = _run_step2(step2, monkeypatch, ids, missing={bad_path})
    assert exc is None, f"parse_invoices raised: {exc!r}"
    assert n == 2
    for rid in ids:
        r = _row(rid)
        if rid == bad_id:
            assert r["status"] == "error" and "not found" in r["error_message"].lower()
        else:
            assert r["status"] == "pending_approval" and r["vendor_name"] == "Parsed Vendor"


def test_nul_byte_from_the_model_is_isolated(step2, monkeypatch, rows):
    """A realistic LLM-garbage case: psycopg2 rejects NUL client-side, BEFORE
    the server sees it, so the transaction is NOT aborted."""
    made = [rows("fetched", f"n{i}") for i in range(2)]
    ids = [rid for rid, _ in made]
    calls = {"n": 0}

    def llm(config, text):
        calls["n"] += 1
        v = "Bad\x00Vendor" if calls["n"] == 1 else "Good Vendor"
        return {"vendor_name": v, "amount_due": 1.0}
    n, exc = _run_step2(step2, monkeypatch, ids, llm=llm)
    assert exc is None, repr(exc)
    assert [_row(i)["status"] for i in ids] == ["error", "pending_approval"]


def test_a_server_side_error_in_one_row_does_not_roll_back_the_others(step2, monkeypatch, rows):
    made = [rows("fetched", f"s{i}") for i in range(3)]
    ids = [rid for rid, _ in made]
    victim = ids[1]

    def sabotage(conn):
        inner = conn.execute

        def execute(sql, params=None):
            if "pending_approval" in sql and params and params[-1] == victim:
                # A genuine server-side failure inside the transaction.
                return inner("SELECT 1/0")
            return inner(sql, params)
        conn.execute = execute

    n, exc = _run_step2(step2, monkeypatch, ids, sabotage=sabotage)
    statuses = [_row(i)["status"] for i in ids]
    assert exc is None, f"parse_invoices escaped with {type(exc).__name__}: {exc}; rows={statuses}"
    assert statuses == ["pending_approval", "error", "pending_approval"]


# ── §6.2 — the parse status gate and run lock on real rows ───────────────────

def _user(roles):
    u = mock.Mock()
    u.is_authenticated = True
    u.is_platform_admin = "admin" in roles
    u.roles = frozenset(roles)
    u.email = "someone@example.com"
    u.has_role.side_effect = lambda *r, portfolio=None: bool(frozenset(roles).intersection(r))
    u.entitled_portfolios.return_value = None
    return u


@pytest.fixture()
def app():
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "ap-pg"
    application.register_blueprint(ap_bp)
    prev = os.environ.get("DASHBOARD_REQUIRE_AUTH")
    os.environ["DASHBOARD_REQUIRE_AUTH"] = "1"
    yield application
    if prev is None:
        os.environ.pop("DASHBOARD_REQUIRE_AUTH", None)
    else:
        os.environ["DASHBOARD_REQUIRE_AUTH"] = prev


def _parse(app, rid, roles=("finance",)):
    import dashboard.blueprints.ap as ap
    run = mock.Mock(return_value=mock.Mock(stdout="", stderr=""))
    with mock.patch("core.auth.current_user", _user(list(roles))), \
         mock.patch.object(ap, "subprocess",
                           mock.Mock(run=run, TimeoutExpired=subprocess.TimeoutExpired)):
        r = app.test_client().post("/api/ap/parse", json={"invoice_id": rid})
    return r, run


def _no_other_running_ap_run():
    from db.connection import get_connection
    with get_connection("office_manager") as c:
        last = c.execute("SELECT status FROM runs WHERE agent_key='ap_checker' "
                         "ORDER BY id DESC LIMIT 1").fetchone()
    return not last or last["status"] != "running"


def test_pending_approval_row_is_refused_and_unchanged(app, rows):
    assert _no_other_running_ap_run()
    rid, _ = rows("pending_approval", "g1")
    before = _row(rid)
    r, run = _parse(app, rid)
    assert r.status_code == 409 and not run.called
    assert _row(rid) == before


def test_fetched_row_is_parsed(app, rows):
    assert _no_other_running_ap_run()
    rid, _ = rows("fetched", "g2")
    r, run = _parse(app, rid)
    assert r.status_code == 200 and run.called
    assert run.call_args[0][0][-2:] == ["--invoice-id", str(rid)]


def test_a_fresh_running_run_blocks_parse(app, rows, running_run):
    rid, _ = rows("fetched", "g3")
    running_run(age_minutes=1)
    r, run = _parse(app, rid)
    assert r.status_code == 409 and not run.called
    assert "in progress" in r.get_json()["error"]


def test_a_21_minute_old_running_run_does_not_block(app, rows, running_run):
    rid, _ = rows("fetched", "g4")
    running_run(age_minutes=21)
    r, run = _parse(app, rid)
    assert r.status_code == 200 and run.called


# ── role boundary on every new or changed route ──────────────────────────────

_ROUTES = [
    ("POST", "/api/ap/parse", {"invoice_id": 1}),
    ("POST", "/api/ap/inbox-trash-batch", {"sources": [f"{INBOX}/_Review/x.pdf"]}),
    ("POST", "/api/ap/inbox-trash", {"source": f"{INBOX}/_Review/x.pdf"}),
    ("POST", "/api/ap/inbox-move", {"source": f"{INBOX}/_Review/x.pdf", "dest_folder": f"{INBOX}/V"}),
    ("POST", "/api/ap/inbox-rename-folder", {"old_name": "A", "new_name": "B"}),
    ("POST", "/api/ap/inbox-rescan", {"path": f"{INBOX}/_Review/x.pdf"}),
    ("DELETE", "/api/ap/invoice/999999999", None),
]


@pytest.mark.parametrize("method, url, body", _ROUTES)
def test_role_boundary(app, running_run, method, url, body):
    """With a FRESH running run in place every one of these routes answers 409
    before touching Drive or a row — so allowed roles reach the 409, and the
    analyst is stopped at 403 first. No side effects either way."""
    running_run(age_minutes=1)
    codes = {}
    for role in ("admin", "finance", "analyst"):
        with mock.patch("core.auth.current_user", _user([role])):
            client = app.test_client()
            r = client.open(url, method=method, json=body)
        codes[role] = r.status_code
    assert codes == {"admin": 409, "finance": 409, "analyst": 403}, codes
