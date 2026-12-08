"""Adversarial tests for the AP Parse-now / Trash-All / triage-cache change (PR #173).

Written by the reviewer, not the implementer, to attack the same invariants
from the outside (docs/internal/CLINE_PROMPT_TEST_AP_PARSE_NOW.md §5). Each test fails
if its invariant is broken. The defects that review found were first pinned
here as strict xfails and are now fixed; these tests are their regression
guards.
"""
from __future__ import annotations

import importlib.util
import inspect
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest import mock

import pytest
from flask import Blueprint, Flask

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"
INBOX = "Invoices/Inbox"


# ── shared fakes ─────────────────────────────────────────────────────────────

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


@pytest.fixture()
def app():
    from dashboard.blueprints.ap import ap_bp
    application = Flask(__name__)
    application.config["TESTING"] = True
    application.secret_key = "ap-adversarial"
    application.register_blueprint(ap_bp)
    return application


class _Store:
    def __init__(self, fail=None, makedirs_exc=None, folders=None, list_exc=None):
        self.moves = []
        self.fail = fail or {}
        self.makedirs_exc = makedirs_exc
        self.folders = folders or {}      # parent -> [folder names]
        self.list_exc = list_exc

    def list_folders(self, path):
        if self.list_exc:
            raise self.list_exc
        return [{"name": n} for n in self.folders.get(path, [])]

    def makedirs(self, path):
        if self.makedirs_exc:
            raise self.makedirs_exc

    def move(self, src, dst):
        self.moves.append((src, dst))
        if src in self.fail:
            raise self.fail[src]
        return f"{dst}/{src.split('/')[-1]}"


class _Conn:
    def __init__(self, rows=None, lookup_exc=None):
        self.rows = rows or []
        self.lookup_exc = lookup_exc
        self.updates = []

    def execute(self, sql, params=None):
        cur = mock.MagicMock()
        if sql.lstrip().upper().startswith("SELECT"):
            if self.lookup_exc:
                raise self.lookup_exc
            cur.fetchall.return_value = self.rows
        else:
            self.updates.append((sql, params))
        return cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _trash(monkeypatch, sources, rows=None, store=None, lookup_exc=None):
    import dashboard.blueprints.ap as ap
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import _common
    store = store or _Store()
    conn = _Conn(rows, lookup_exc)
    monkeypatch.setattr(_common, "get_or_default_store", lambda s=None: store)
    monkeypatch.setattr(ap, "get_connection", lambda _m: conn)
    return ap._ap_trash_batch(sources, INBOX), store, conn


# ── _ap_inbox_safe_path ──────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "Invoices/Inbox/../x",
    "Invoices/Inbox/..",
    "Invoices/Inbox/_Trash",
    "Invoices/Inbox/_Trash/x.pdf",
    "Invoices/InboxX/x.pdf",              # prefix collision
    "Invoices/Inbox2",
    "/Invoices/Inbox/x.pdf",              # absolute
    "Invoices/Vendor/filed.pdf",          # a FILED invoice
    "",
    None,
    123,
    "Invoices/Inbox/a/../../Other/x.pdf",
])
def test_safe_path_rejects(path):
    from dashboard.blueprints.ap import _ap_inbox_safe_path
    assert _ap_inbox_safe_path(path, INBOX) is None


@pytest.mark.parametrize("path, expected", [
    ("Invoices/Inbox", "Invoices/Inbox"),                    # bare root — allowed (move dest)
    ("Invoices/Inbox/./x.pdf", "Invoices/Inbox/x.pdf"),
    ("Invoices/Inbox//x.pdf", "Invoices/Inbox/x.pdf"),
    ("Invoices\\Inbox\\x.pdf", "Invoices/Inbox/x.pdf"),      # Windows separators
    ("Invoices/Inbox/Vendor/x.pdf", "Invoices/Inbox/Vendor/x.pdf"),
])
def test_safe_path_normalises(path, expected):
    from dashboard.blueprints.ap import _ap_inbox_safe_path
    assert _ap_inbox_safe_path(path, INBOX) == expected


def test_safe_path_rejects_case_variant_of_trash():
    from dashboard.blueprints.ap import _ap_inbox_safe_path
    assert _ap_inbox_safe_path("Invoices/Inbox/_trash/x.pdf", INBOX) is None


def test_safe_path_does_not_silently_rename_the_target():
    from dashboard.blueprints.ap import _ap_inbox_safe_path
    assert _ap_inbox_safe_path("Invoices/Inbox/x.pdf ", INBOX) is None
    assert _ap_inbox_safe_path(" Invoices/Inbox/x.pdf", INBOX) is None


# ── _ap_trash_batch: what a source may be ────────────────────────────────────

def test_trash_refuses_the_inbox_root_itself(monkeypatch):
    results, store, _ = _trash(monkeypatch, [INBOX])
    assert store.moves == [], f"the inbox root was handed to store.move: {store.moves}"
    assert results[0]["ok"] is False
    assert "root" in results[0]["error"]


def test_trash_refuses_a_folder_source(monkeypatch):
    store = _Store(folders={INBOX: ["Panel Polishers", "_Review"]})
    results, store, _ = _trash(monkeypatch, [f"{INBOX}/Panel Polishers",
                                             f"{INBOX}/_Review/a.pdf"], store=store)
    assert store.moves == [(f"{INBOX}/_Review/a.pdf", f"{INBOX}/_Trash")], store.moves
    assert results[0] == {"source": f"{INBOX}/Panel Polishers", "ok": False,
                          "error": "is a folder, not a file"}
    assert results[1]["ok"] is True


def test_an_unlistable_parent_fails_closed(monkeypatch):
    store = _Store(list_exc=RuntimeError("drive 503"))
    results, store, _ = _trash(monkeypatch, [f"{INBOX}/_Review/a.pdf"], store=store)
    assert store.moves == []
    assert results[0]["error"] == "could not verify the path is a file"


def test_duplicate_path_in_one_batch_is_moved_at_most_once_successfully(monkeypatch):
    """The second move of the same path must not report a second success that
    hides a real failure — the store says the file is gone, which the batch
    reports as already_gone."""
    p = f"{INBOX}/_Review/a.pdf"
    store = _Store()
    seen = set()

    def move(src, dst):
        store.moves.append((src, dst))
        if src in seen:
            raise FileNotFoundError(src)
        seen.add(src)
        return f"{dst}/a.pdf"
    store.move = move
    results, store, _ = _trash(monkeypatch, [p, p], store=store)
    assert [r["ok"] for r in results] == [True, True]
    assert results[1].get("already_gone") is True
    assert len(store.moves) == 2, "documenting: a duplicate path costs a second Drive call"


@pytest.mark.parametrize("status, allowed", [
    ("unrouted", True), ("filed", True), ("dismissed", True), ("review", True),
    ("fetched", False), ("error", False), ("pending_approval", False),
    ("approved", False), ("parsed", False),
])
def test_status_guard(monkeypatch, status, allowed):
    p = f"{INBOX}/_Review/a.pdf"
    results, store, _ = _trash(monkeypatch, [p],
                               rows=[{"id": 9, "status": status, "inbox_path": p}])
    assert results[0]["ok"] is allowed
    assert bool(store.moves) is allowed


def test_an_unknown_status_is_trashed(monkeypatch):
    """Documenting the fail-OPEN default: a status in no list (e.g. a future
    'parsing') is not protected. The guard is a denylist."""
    p = f"{INBOX}/_Review/a.pdf"
    results, store, _ = _trash(monkeypatch, [p],
                               rows=[{"id": 9, "status": "parsing", "inbox_path": p}])
    assert results[0]["ok"] is True


def test_makedirs_failure_fails_every_valid_item_and_moves_nothing(monkeypatch):
    nvsd = [f"{INBOX}/_Review/a.pdf", "Invoices/Vendor/filed.pdf", f"{INBOX}/_Review/b.pdf"]
    store = _Store(makedirs_exc=RuntimeError("drive 503"))
    results, store, _ = _trash(monkeypatch, nvsd, store=store)
    assert store.moves == []
    assert [r["source"] for r in results] == nvsd, "results must stay in request order"
    assert [r["ok"] for r in results] == [False, False, False]
    assert "trash folder unavailable" in results[0]["error"]
    assert "outside the AP inbox" in results[1]["error"]


def test_lookup_failure_fails_every_valid_item_in_order(monkeypatch):
    nvsd = [f"{INBOX}/_Review/a.pdf", "../etc/passwd", f"{INBOX}/_Review/b.pdf"]
    results, store, _ = _trash(monkeypatch, nvsd, lookup_exc=RuntimeError("db down"))
    assert store.moves == []
    assert [r["source"] for r in results] == nvsd
    assert [r["error"] for r in results] == [
        "pipeline check failed", "path is outside the AP inbox", "pipeline check failed"]


def test_review_row_is_dismissed_without_touching_error_message(monkeypatch):
    p = f"{INBOX}/_Review/a.pdf"
    results, store, conn = _trash(monkeypatch, [p],
                                  rows=[{"id": 9, "status": "review", "inbox_path": p}])
    assert results[0]["ok"] is True
    assert len(conn.updates) == 1
    sql, params = conn.updates[0]
    assert "status='dismissed'" in sql and "error_message" not in sql
    assert params == ([9],)


# ── /api/ap/parse input handling ─────────────────────────────────────────────

class _GateConn:
    def __init__(self, status="fetched"):
        self.status = status
        self.params = []

    def execute(self, sql, params=None):
        self.params.append(params)
        cur = mock.MagicMock()
        cur.fetchone.return_value = {"status": self.status, "vendor_name": "V",
                                     "amount_due": 1.0, "due_date": None,
                                     "billed_to_llc": None, "invoice_number": None,
                                     "description": None, "error_message": None}
        return cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass


def _parse(app, body):
    import dashboard.blueprints.ap as ap
    conn = _GateConn()
    run = mock.Mock(return_value=mock.Mock(stdout="", stderr=""))
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "_ap_fetch_running_run", lambda: None), \
         mock.patch.object(ap, "get_connection", lambda _m: conn), \
         mock.patch.object(ap, "subprocess",
                           mock.Mock(run=run, TimeoutExpired=subprocess.TimeoutExpired)), \
         mock.patch.object(ap, "_invalidate_triage_cache", mock.Mock()):
        r = app.test_client().post("/api/ap/parse", json=body)
    argv = run.call_args[0][0] if run.called else None
    return r.status_code, argv


@pytest.mark.parametrize("value", [0, None, [231], {"id": 1}, "abc", "", "1e3"])
def test_parse_rejects_non_integers_before_any_subprocess(app, value):
    code, argv = _parse(app, {"invoice_id": value})
    assert code == 400 and argv is None


def test_parse_argv_is_always_a_canonical_int(app):
    """Whatever is accepted, argv carries str(int) — never caller text."""
    for v in ("231", 231):
        code, argv = _parse(app, {"invoice_id": v})
        assert code == 200 and argv[-2:] == ["--invoice-id", "231"]


def test_parse_rejects_boolean(app):
    code, argv = _parse(app, {"invoice_id": True})
    assert code == 400 and argv is None


def test_parse_rejects_float(app):
    code, argv = _parse(app, {"invoice_id": 231.9})
    assert code == 400 and argv is None


@pytest.mark.parametrize("value", [-1, 2**31, 10**20])
def test_parse_out_of_range_id_is_a_400_before_the_db(app, value):
    code, argv = _parse(app, {"invoice_id": value})
    assert code == 400 and argv is None


def test_parse_unknown_id_is_a_404_without_a_subprocess(app):
    import dashboard.blueprints.ap as ap
    run = mock.Mock()
    conn = mock.MagicMock()
    conn.__enter__.return_value = conn
    conn.execute.return_value.fetchone.return_value = None
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "_ap_fetch_running_run", lambda: None), \
         mock.patch.object(ap, "get_connection", lambda _m: conn), \
         mock.patch.object(ap, "subprocess", mock.Mock(run=run)):
        r = app.test_client().post("/api/ap/parse", json={"invoice_id": 987654})
    assert r.status_code == 404 and not run.called


def test_parse_timeout_reports_the_rows_real_status(app):
    """A killed parse leaves the row as the gate read it — `error` stays
    `error`, it is not reported as `fetched`."""
    import dashboard.blueprints.ap as ap
    conn = _GateConn(status="error")
    run = mock.Mock(side_effect=subprocess.TimeoutExpired(cmd="x", timeout=25))
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "_ap_fetch_running_run", lambda: None), \
         mock.patch.object(ap, "get_connection", lambda _m: conn), \
         mock.patch.object(ap, "subprocess",
                           mock.Mock(run=run, TimeoutExpired=subprocess.TimeoutExpired)):
        r = app.test_client().post("/api/ap/parse", json={"invoice_id": 5})
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] is False and body["status"] == "error"


def test_rescan_refuses_a_path_outside_the_inbox(app):
    import dashboard.blueprints.ap as ap
    with mock.patch("core.auth.current_user", _user(["finance"])), \
         mock.patch.object(ap, "_ap_fetch_running_run", lambda: None), \
         mock.patch.object(ap, "_get_ap_inbox_root", lambda: INBOX):
        r = app.test_client().post("/api/ap/inbox-rescan",
                                   json={"path": "Invoices/Vendor/filed.pdf"})
    assert r.status_code == 400


# ── step2_parse.parse_invoices ───────────────────────────────────────────────

@pytest.fixture(scope="module")
def step2():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("step2_adv", SCRIPTS / "step2_parse.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(SCRIPTS))


class _S2Conn:
    def __init__(self, rows, fail_update_for=None):
        self.rows = rows
        self.fail_update_for = fail_update_for
        self.updates = []
        self.other = []

    def close(self):
        pass

    def execute(self, sql, params=None):
        cur = mock.MagicMock()
        if sql.lstrip().upper().startswith("SELECT"):
            cur.fetchall.return_value = self.rows
            return cur
        if "pending_approval" in sql and params and params[-1] == self.fail_update_for:
            raise RuntimeError("simulated UPDATE failure")
        if "UPDATE invoices" in sql:
            self.updates.append((sql, params))
        else:
            self.other.append(sql.strip())
        return cur


class _S2Store:
    def __init__(self, missing=()):
        self.missing = set(missing)

    def download_to_temp(self, path):
        if path is None:
            raise TypeError("path is None")
        if path in self.missing:
            raise FileNotFoundError(f"File not found in Drive: {path}")
        return Path("/nonexistent-tmp") / Path(path).name


def _wire_s2(step2, monkeypatch, conn, store, committed):
    monkeypatch.setattr(step2, "init_db", lambda config=None: True)
    monkeypatch.setattr(step2, "open_db", lambda config=None: (conn, None, None))
    monkeypatch.setattr(step2, "save_db",
                        lambda c, d=None, t=None: committed.append(len(conn.updates)))
    monkeypatch.setattr(step2, "get_or_default_store", lambda s=None: store)
    monkeypatch.setattr(step2, "extract_pdf_text", lambda p, max_pages=10: "TEXT")
    monkeypatch.setattr(step2, "call_llm", lambda config, text: {
        "vendor_name": "V", "amount_due": 1.0, "invoice_number": "1"})


def _rows(*ids, missing=None, none_path=None):
    return [{"id": i, "inbox_path": None if i == none_path else f"{INBOX}/V/{i}.pdf"}
            for i in ids]


def _outcome(conn):
    return {p[-1]: ("ok" if "pending_approval" in s else "error") for s, p in conn.updates}


@pytest.mark.parametrize("bad_position", ["first", "middle", "last"])
def test_good_rows_are_committed_wherever_the_bad_row_sits(step2, monkeypatch, bad_position):
    ids = [1, 2, 3]
    bad = {"first": 1, "middle": 2, "last": 3}[bad_position]
    conn = _S2Conn(_rows(*ids))
    store = _S2Store(missing={f"{INBOX}/V/{bad}.pdf"})
    committed = []
    _wire_s2(step2, monkeypatch, conn, store, committed)
    n = step2.parse_invoices({"llcs": []})
    assert n == 2
    assert committed == [3], "save_db must run once, after all three outcomes"
    assert _outcome(conn) == {i: ("error" if i == bad else "ok") for i in ids}


def test_row_with_null_inbox_path_is_an_error_not_a_crash(step2, monkeypatch):
    conn = _S2Conn(_rows(1, 2, none_path=1))
    committed = []
    _wire_s2(step2, monkeypatch, conn, _S2Store(), committed)
    assert step2.parse_invoices({"llcs": []}) == 1
    assert _outcome(conn) == {1: "error", 2: "ok"}


def test_cleanup_tempfile_raising_does_not_lose_the_row(step2, monkeypatch):
    conn = _S2Conn(_rows(1, 2))
    committed = []
    _wire_s2(step2, monkeypatch, conn, _S2Store(), committed)
    calls = {"n": 0}

    def boom(p):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("cleanup failed")
    monkeypatch.setattr(step2, "cleanup_tempfile", boom)
    step2.parse_invoices({"llcs": []})
    assert committed, "save_db must still run"
    assert _outcome(conn)[2] == "ok"


def test_update_failure_is_recorded_and_the_loop_continues_on_a_fake(step2, monkeypatch):
    """On a FAKE connection the except-branch error UPDATE succeeds. The real
    Postgres behaviour is in tests/integration/test_ap_parse_now_pg.py — an
    aborted transaction refuses that second UPDATE."""
    conn = _S2Conn(_rows(1, 2), fail_update_for=1)
    committed = []
    _wire_s2(step2, monkeypatch, conn, _S2Store(), committed)
    assert step2.parse_invoices({"llcs": []}) == 1
    assert _outcome(conn) == {1: "error", 2: "ok"}
    # the failed row is rolled back to its savepoint; every row's savepoint ends
    assert conn.other.count("ROLLBACK TO SAVEPOINT step2_row") == 1
    assert conn.other.count("SAVEPOINT step2_row") == 2
    assert conn.other.count("RELEASE SAVEPOINT step2_row") == 2


def test_dry_run_takes_no_savepoints(step2, monkeypatch):
    conn = _S2Conn(_rows(1))
    committed = []
    _wire_s2(step2, monkeypatch, conn, _S2Store(), committed)
    step2.parse_invoices({"llcs": []}, dry_run=True)
    assert conn.other == [] and conn.updates == []


# ── the triage-cache guard has teeth ─────────────────────────────────────────

def _blueprint_with(extra_src: str):
    """A copy of ap_bp's deferred registrations plus one throwaway route."""
    import dashboard.blueprints.ap as ap
    bp = Blueprint("ap", ap.__name__)
    bp.deferred_functions = list(ap.ap_bp.deferred_functions)
    ns = {}
    exec(textwrap.dedent(extra_src), {"bp": bp, "jsonify": lambda *a, **k: None}, ns)
    return bp


def _run_guard(monkeypatch, bp):
    import dashboard.blueprints.ap as ap
    sys.path.insert(0, str(ROOT / "tests" / "unit"))
    try:
        import test_ap_triage_cache_guard as guard
    finally:
        sys.path.pop(0)
    monkeypatch.setattr(ap, "ap_bp", bp)
    guard.test_every_mutating_ap_route_clears_the_triage_cache()


def test_guard_fails_when_a_new_mutating_route_skips_the_invalidation(monkeypatch, tmp_path):
    src = tmp_path / "throwaway_route.py"
    src.write_text(textwrap.dedent('''
        @bp.route("/api/ap/throwaway", methods=["POST"])
        def api_ap_throwaway():
            return jsonify({"ok": True})
    '''))
    # inspect.getsource needs a real file
    import dashboard.blueprints.ap as ap
    spec = importlib.util.spec_from_file_location("throwaway_route", src)
    mod = importlib.util.module_from_spec(spec)
    bp = Blueprint("ap", ap.__name__)
    bp.deferred_functions = list(ap.ap_bp.deferred_functions)
    mod.bp = bp
    mod.jsonify = lambda *a, **k: None
    spec.loader.exec_module(mod)
    with pytest.raises(AssertionError, match="api_ap_throwaway"):
        _run_guard(monkeypatch, bp)


def test_guard_is_not_satisfied_by_a_comment(monkeypatch, tmp_path):
    src = tmp_path / "commented_route.py"
    src.write_text(textwrap.dedent('''
        @bp.route("/api/ap/commented", methods=["POST"])
        def api_ap_commented():
            # TODO: call _invalidate_triage_cache() here
            return jsonify({"ok": True})
    '''))
    import dashboard.blueprints.ap as ap
    spec = importlib.util.spec_from_file_location("commented_route", src)
    mod = importlib.util.module_from_spec(spec)
    bp = Blueprint("ap", ap.__name__)
    bp.deferred_functions = list(ap.ap_bp.deferred_functions)
    mod.bp = bp
    mod.jsonify = lambda *a, **k: None
    spec.loader.exec_module(mod)
    with pytest.raises(AssertionError, match="api_ap_commented"):
        _run_guard(monkeypatch, bp)


# ── match_vendor_folder fallback ─────────────────────────────────────────────

def _mvf():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import _common
    return _common


def test_fallback_with_empty_folder_list():
    c = _mvf()
    folder, conf, _ = c.match_vendor_folder(None, INBOX, "Acme", folders=[], fallback="_Unmatched")
    assert (folder, conf) == ("_Unmatched", 0.0)
    folder, _, _ = c.match_vendor_folder(None, INBOX, "Acme", folders=[])
    assert folder == c.REVIEW_FOLDER


def test_fallback_when_the_model_invents_a_folder(monkeypatch):
    c = _mvf()
    import core.gemini_helper as gh
    monkeypatch.setattr(gh, "call_gemini_json",
                        lambda *a, **k: {"folder": "Totally New Vendor", "confidence": 0.99})
    folder, conf, reason = c.match_vendor_folder(
        None, INBOX, "Zzz", folders=["Panel Polishers", "Heliodyne"], fallback="_Unmatched")
    assert folder == "_Unmatched" and conf == 0.0 and "unknown folder" in reason


def test_fallback_when_the_model_is_unsure(monkeypatch):
    c = _mvf()
    import core.gemini_helper as gh
    monkeypatch.setattr(gh, "call_gemini_json",
                        lambda *a, **k: {"folder": "Heliodyne", "confidence": 0.5})
    folder, _, _ = c.match_vendor_folder(
        None, INBOX, "Zzz", folders=["Panel Polishers", "Heliodyne"], fallback="_Unmatched")
    assert folder == "_Unmatched"


# ── base_agent._run_script ───────────────────────────────────────────────────

def _agent(tmp_path, body: str):
    from agents.base_agent import BaseAgent
    script = tmp_path / "child.py"
    script.write_text(textwrap.dedent(body))

    class _A(BaseAgent):
        key = "adv"
        name = "adv"

        def build_args(self, params):
            return []

    a = _A.__new__(_A)
    a.key, a.name = "adv", "adv"
    a.project_path = tmp_path
    a.script_path = script
    a._build_env = lambda: dict(os.environ)
    return a, script


def test_interleaved_streams_are_each_complete_and_ordered(tmp_path):
    a, script = _agent(tmp_path, """
        import sys
        for i in range(3000):
            print(f"out {i}", flush=True)
            print(f"err {i} " + "x" * 40, file=sys.stderr, flush=True)
    """)
    r = a._run_script(script, [], timeout=60)
    assert r.returncode == 0
    out = [ln for ln in r.stdout.splitlines() if ln.startswith("out ")]
    err = [ln for ln in r.stderr.splitlines() if ln.startswith("err ")]
    assert out == [f"out {i}" for i in range(3000)]
    assert [ln.split()[1] for ln in err] == [str(i) for i in range(3000)]


def test_silent_child(tmp_path):
    a, script = _agent(tmp_path, "pass\n")
    r = a._run_script(script, [], timeout=30)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_timeout_returns_promptly(tmp_path):
    a, script = _agent(tmp_path, """
        import time, sys
        print("started", flush=True)
        time.sleep(60)
    """)
    t0 = time.monotonic()
    r = a._run_script(script, [], timeout=2)
    elapsed = time.monotonic() - t0
    assert r.returncode == -1 and "TIMEOUT" in r.stderr
    assert "started" in r.stdout
    assert elapsed < 6, f"timeout path took {elapsed:.1f}s"


def test_timeout_with_a_grandchild_holding_the_pipe_is_bounded(tmp_path):
    """kill() reaches only the direct child; a grandchild that inherited the
    pipes keeps them open, so the readers never see EOF. The join is bounded
    (5 s per thread), so the call must still return within ~timeout + 10 s."""
    a, script = _agent(tmp_path, """
        import subprocess, sys, time
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(40)"])
        time.sleep(60)
    """)
    t0 = time.monotonic()
    r = a._run_script(script, [], timeout=2)
    elapsed = time.monotonic() - t0
    assert r.returncode == -1
    assert elapsed < 14, f"timeout path took {elapsed:.1f}s"


# ── run_history.finish_run tails ─────────────────────────────────────────────

@pytest.mark.parametrize("stdout, stderr, exp_out, exp_err", [
    (None, None, "", ""),
    ("", "", "", ""),
    ("a" * 9000 + "END", "b" * 9000 + "TAIL", ("a" * 9000 + "END")[-8000:], ("b" * 9000 + "TAIL")[-8000:]),
])
def test_finish_run_tails(stdout, stderr, exp_out, exp_err):
    from core.run_history import RunHistory
    rh = RunHistory.__new__(RunHistory)
    conn = mock.MagicMock()
    rh._connect = lambda: conn
    rh.finish_run(1, 0, stdout, stderr, 1.0)
    params = conn.execute.call_args[0][1]
    assert params[4] == exp_out and params[5] == exp_err
    assert len(params[4]) <= 8000 and len(params[5]) <= 8000


# ── the shipped trash test file itself ───────────────────────────────────────

def test_inbox_trash_single_route_shares_the_batch_guard():
    import dashboard.blueprints.ap as ap
    src = inspect.getsource(ap.api_ap_inbox_trash)
    assert "_ap_trash_batch(" in src


def test_unmatched_is_not_offered_as_a_vendor_folder():
    c = _mvf()

    class _S:
        def list_folders(self, root):
            return [{"name": n} for n in ("Heliodyne", "_Review", "_Trash", "_Unmatched")]
    assert c.list_vendor_folders(_S(), INBOX) == ["Heliodyne"]
