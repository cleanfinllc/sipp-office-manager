"""A deleted invoice row is re-queued from the scan log, never lost.

On 2026-10-13/14 the Inbox Triage "Delete all missing records" action removed
~219 rows; the messages kept their Completed label, so intake never saw them
again and ap_db had no record of 45 invoices it once saved. The scan log is
the ledger that survives; `--requeue-lost` rebuilds the queue from it.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
AP = ROOT / "modules" / "ap-checker" / "scripts"
sys.path.insert(0, str(AP))


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def step1():
    return _load("ap_step1_requeue_test", AP / "step1_fetch.py")


@pytest.fixture(scope="module")
def step4():
    return _load("ap_step4_requeue_test", AP / "step4_file.py")


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Conn:
    """Scan log + invoices, shaped like production rows."""

    def __init__(self, lost):
        self.lost = lost            # list of (gmail_message_id, notes)
        self.writes = []

    def execute(self, sql, params=()):
        low = " ".join(sql.split()).lower()
        if low.startswith("select s.gmail_message_id"):
            return _Cur([{"gmail_message_id": m, "notes": n} for m, n in self.lost])
        if low.startswith("insert into ap_scan_log"):
            self.writes.append(tuple(params))
            return _Cur([])
        raise AssertionError(low[:80])


class _Provider:
    def __init__(self, fail_on=None):
        self.labels = [{"id": "L_src", "name": "Acme-invoice"},
                       {"id": "L_done", "name": "Acme-invoice/Completed"}]
        self.calls = []
        self.fail_on = fail_on

    def list_labels(self):
        return self.labels

    def create_label(self, name):
        raise AssertionError("labels exist; nothing should be created")

    def modify_message_labels(self, message_id, add_label_ids=None, remove_label_ids=None):
        if message_id == self.fail_on:
            raise RuntimeError("transient 503")
        self.calls.append((message_id, tuple(add_label_ids or []), tuple(remove_label_ids or [])))


CONFIG = {"gmail": {"source_label": "Acme-invoice", "completed_label": "Acme-invoice/Completed"}}
LOST = [("19a0000000000002", "1 invoice(s) saved for vendor 'Acme Pest'"),
        ("19a0000000000004", "1 invoice(s) saved for vendor 'Bright Line Electric'")]


class TestRequeue:
    def test_lost_messages_get_the_completed_label_removed_and_a_requeued_verdict(self, step1):
        conn = _Conn(LOST)
        prov = _Provider()
        n = step1.requeue_lost(CONFIG, dry_run=False, conn=conn, provider=prov)
        assert n == 2
        assert prov.calls == [("19a0000000000002", ("L_src",), ("L_done",)),
                              ("19a0000000000004", ("L_src",), ("L_done",))]
        assert [w[1] for w in conn.writes] == ["requeued", "requeued"]
        assert all("Completed label removed" in w[2] for w in conn.writes)

    def test_dry_run_touches_nothing(self, step1):
        conn = _Conn(LOST)
        prov = _Provider()
        assert step1.requeue_lost(CONFIG, dry_run=True, conn=conn, provider=prov) == 2
        assert prov.calls == [] and conn.writes == []

    def test_a_relabel_failure_is_not_recorded_so_it_retries(self, step1):
        conn = _Conn(LOST)
        prov = _Provider(fail_on="19a0000000000002")
        n = step1.requeue_lost(CONFIG, dry_run=False, conn=conn, provider=prov)
        assert n == 1
        assert [w[0] for w in conn.writes] == ["19a0000000000004"]

    def test_nothing_lost_is_a_quiet_no_op(self, step1):
        conn = _Conn([])
        prov = _Provider()
        assert step1.requeue_lost(CONFIG, dry_run=False, conn=conn, provider=prov) == 0
        assert prov.calls == [] and conn.writes == []

    def test_lost_query_keys_on_the_latest_verdict_and_absent_row(self, step1):
        """A later 'deleted' or 'requeued' verdict must win over the old 'ok'."""
        src = (AP / "step1_fetch.py").read_text()
        block = src.split("def lost_messages")[1].split("def requeue_lost")[0]
        assert "max(id)" in block and "s.result = 'ok'" in block
        assert "NOT EXISTS (SELECT 1 FROM invoices" in block

    def test_fetch_retries_requeued_messages(self, step1):
        assert step1.RETRY_RESULTS == ("error", "requeued")
        src = (AP / "step1_fetch.py").read_text()
        assert "if prior_result not in RETRY_RESULTS:" in src
        assert 'if prior_result != "error":' not in src


class TestFilingCollision:
    def _store(self, existing):
        return SimpleNamespace(exists=lambda p: p in existing, delete=lambda p: None)

    def test_paid_row_reuses_the_filed_copy(self, step4):
        row = {"status": "paid"}
        store = self._store({"Invoices/OM - Pine Hollow - Acme Pest (pest control)/Acme Pest Invoice #2500417.pdf"})
        got = step4._already_filed_copy(row, "Invoices/Inbox/Acme Pest (pest control)/Acme Pest Invoice #2500417.pdf",
                                        "Invoices", "OM - Pine Hollow - Acme Pest (pest control)", store)
        assert got == "Invoices/OM - Pine Hollow - Acme Pest (pest control)/Acme Pest Invoice #2500417.pdf"

    def test_no_existing_copy_means_a_normal_move(self, step4):
        assert step4._already_filed_copy({"status": "paid"}, "Invoices/Inbox/x/a.pdf", "Invoices",
                                         "Vendor", self._store(set())) is None

    def test_approved_rows_and_unrouted_are_untouched(self, step4):
        store = self._store({"Invoices/Vendor/a.pdf"})
        assert step4._already_filed_copy({"status": "approved"}, "Invoices/Inbox/x/a.pdf",
                                         "Invoices", "Vendor", store) is None
        assert step4._already_filed_copy({"status": "paid"}, "Invoices/Inbox/x/a.pdf",
                                         "Invoices", "_Unrouted", store) is None

    def test_filing_loop_drops_the_inbox_copy_when_already_filed(self):
        src = (AP / "step4_file.py").read_text()
        block = src.split("existing = _already_filed_copy(")[1].split("filed_path = move_pdf(")[0]
        assert "store.delete(pdf_path)" in block and "filed_path = existing" in block


def test_runner_runs_requeue_before_fetch_and_wrapper_emits_it():
    src = (AP / "run-ap-checker.py").read_text()
    assert src.index("requeue_lost(config") < src.index("# Step 1 - Fetch")
    assert '"--requeue-lost"' in src
    from agents.ap_checker import APCheckerAgent
    agent = APCheckerAgent.__new__(APCheckerAgent)
    agent.config = {"default_args": []}
    agent.script_path = AP / "run-ap-checker.py"   # flags are derived from it
    assert "--requeue-lost" in agent.build_args({"--requeue-lost": True})
    assert "--requeue-lost" not in agent.build_args({})


def test_delete_route_refuses_ledger_rows_and_audits_the_rest():
    src = (ROOT / "dashboard" / "blueprints" / "ap.py").read_text()
    body = src.split("def api_ap_invoice_delete")[1].split("@ap_bp.route")[0]
    assert "FROM invoices WHERE id = ?" in body
    assert 'in ("filed", "paid") or row["filed_path"]' in body and "409" in body
    assert "INSERT INTO ap_scan_log" in body and '"deleted"' in body
    assert body.index("INSERT INTO ap_scan_log") < body.index("UPDATE invoices SET status = 'deleted'")


# ── Nothing deletes a row; the whole label history is sweepable ─────────────

class _SweepConn(_Conn):
    """Adds the two queries the mailbox sweep issues."""

    def __init__(self, lost, verdicts, have_rows):
        super().__init__(lost)
        self.verdicts = verdicts        # message id -> latest result
        self.have_rows = have_rows      # message ids with an invoices row (any status)

    def execute(self, sql, params=()):
        low = " ".join(sql.split()).lower()
        if low.startswith("select s.gmail_message_id, s.result"):
            return _Cur([{"gmail_message_id": m, "result": r} for m, r in self.verdicts.items()])
        if "select distinct gmail_message_id from invoices" in low:
            ids = params[0]
            return _Cur([{"gmail_message_id": m} for m in ids if m in self.have_rows])
        return super().execute(sql, params)


class _SweepProvider(_Provider):
    def __init__(self, completed_ids):
        super().__init__()
        self.completed_ids = completed_ids
        self.fetch_calls = []

    def fetch_messages(self, query="", labels=None, hydrate=True, max_results=50,
                       page_token=None, folder_scope="default", **kw):
        self.fetch_calls.append((tuple(labels or []), folder_scope))
        return SimpleNamespace(messages=[SimpleNamespace(message_id=i) for i in self.completed_ids],
                               next_page_token=None)


class TestMailboxSweep:
    def test_completed_messages_without_rows_are_requeued_even_if_the_log_never_saw_them(self, step1):
        conn = _SweepConn(lost=[], verdicts={"m_err": "error"},
                          have_rows={"m_has_row", "m_soft_deleted"})
        prov = _SweepProvider(["m_never_logged", "m_err", "m_has_row", "m_soft_deleted",
                               "m_skipped"])
        conn.verdicts["m_skipped"] = "skipped"
        n = step1.requeue_lost(CONFIG, dry_run=False, conn=conn, provider=prov)
        requeued = {c[0] for c in prov.calls}
        assert requeued == {"m_never_logged", "m_err"}
        assert prov.fetch_calls == [(("Acme-invoice/Completed",), "anywhere")]
        assert n == 2

    def test_soft_deleted_row_is_a_decision_not_a_loss(self, step1):
        """A row marked deleted still has its gmail_message_id, so the sweep
        leaves the message alone."""
        conn = _SweepConn(lost=[], verdicts={}, have_rows={"m_soft_deleted"})
        prov = _SweepProvider(["m_soft_deleted"])
        assert step1.requeue_lost(CONFIG, dry_run=False, conn=conn, provider=prov) == 0

    def test_scan_log_and_sweep_results_are_unioned_without_duplicates(self, step1):
        conn = _SweepConn(lost=LOST, verdicts={}, have_rows=set())
        prov = _SweepProvider([LOST[0][0], "m_extra"])
        n = step1.requeue_lost(CONFIG, dry_run=False, conn=conn, provider=prov)
        assert n == 3
        assert [c[0] for c in prov.calls] == [LOST[0][0], LOST[1][0], "m_extra"]


def test_nothing_deletes_an_invoice_row_any_more():
    """Hard deletes are how 219 rows vanished with no record. Both former
    writers now set status='deleted'."""
    ap_py = (ROOT / "dashboard" / "blueprints" / "ap.py").read_text()
    assert "DELETE FROM invoices" not in ap_py
    body = ap_py.split("def api_ap_invoice_delete")[1].split("@ap_bp.route")[0]
    assert "UPDATE invoices SET status = 'deleted'" in body
    dedup = (ROOT / "scripts" / "dedup-cleanup.py").read_text()
    assert "DELETE FROM invoices" not in dedup
    assert "status = 'deleted'" in dedup
    # and the status is terminal everywhere a terminal status is listed
    # (was hand-typed SQL lists; now one definition in _common, D6)
    import sys
    sys.path.insert(0, str(AP))
    import _common
    assert "deleted" in _common.TERMINAL_STATUSES
    assert "deleted" not in _common.ACTIVE_STATUSES
    assert "deleted" not in _common.OPEN_STATUSES
    assert "_TERMINAL = set(TERMINAL_STATUSES)" in ap_py
    step1 = (AP / "step1_fetch.py").read_text()
    assert "status IN {sql_in(ACTIVE_STATUSES)}" in step1
    html = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    assert "deleted:          ['ap-gray',   'Deleted']" in html
    assert "nothing is removed" in html


def test_dedup_never_groups_unparsed_rows_or_deleted_ones():
    """NULL = NULL under GROUP BY: 33 distinct review PDFs with nothing
    extracted were one 'duplicate group' on 2026-11-09. A duplicate needs an
    identity (vendor, amount, date) to share, and a soft-deleted row is out."""
    src = (ROOT / "scripts" / "dedup-cleanup.py").read_text()
    assert "AND vendor_name IS NOT NULL AND amount_due IS NOT NULL AND invoice_date IS NOT NULL" in src
    assert src.count("AND status <> 'deleted'") == 2


# ── Filing commits per row and never loses a paid row ───────────────────────

class TestFilingResilience:
    def test_commit_happens_per_row_and_on_error(self):
        src = (AP / "step4_file.py").read_text()
        loop = src.split("for row in rows:")[1].split("if not dry_run:\n        save_db(")[0]
        assert loop.count("conn.commit()") >= 3, \
            "a killed run must keep every row it finished (2026-11-09: 28 PDFs moved, 0 rows updated)"

    def test_paid_row_keeps_its_status_when_filing_fails(self):
        src = (AP / "step4_file.py").read_text()
        block = src.split("logger.error(\"Error filing invoice %d: %s\"")[1].split("if not dry_run:\n        save_db(")[0]
        assert 'if row["status"] == "paid":' in block
        assert "SET error_message=? WHERE id=?" in block
        assert "SET status='error'" in block

    def test_paid_row_with_filed_copy_and_no_inbox_copy_is_settled(self, step4, monkeypatch):
        monkeypatch.setattr(step4, "resolve_destination_folder",
                            lambda row, vm, root, cfg, pdf_path=None, store=None: ("OM - Pine Hollow - Acme Pest (pest control)", "map"))
        store = SimpleNamespace(exists=lambda p: p == "Invoices/OM - Pine Hollow - Acme Pest (pest control)/Acme Pest Invoice #2500417.pdf")
        got = step4._settled_without_inbox_copy(
            {"status": "paid"}, "Invoices/Inbox/Acme Pest (pest control)/Acme Pest Invoice #2500417.pdf",
            "Invoices", {}, {}, store)
        assert got == ("Invoices/OM - Pine Hollow - Acme Pest (pest control)/Acme Pest Invoice #2500417.pdf",
                       "OM - Pine Hollow - Acme Pest (pest control)")

    def test_settled_check_applies_to_paid_rows_only_and_needs_the_file(self, step4, monkeypatch):
        monkeypatch.setattr(step4, "resolve_destination_folder",
                            lambda *a, **k: ("Vendor", "map"))
        store = SimpleNamespace(exists=lambda p: True)
        assert step4._settled_without_inbox_copy({"status": "approved"}, "Invoices/Inbox/x/a.pdf",
                                                 "Invoices", {}, {}, store) is None
        store_missing = SimpleNamespace(exists=lambda p: False)
        assert step4._settled_without_inbox_copy({"status": "paid"}, "Invoices/Inbox/x/a.pdf",
                                                 "Invoices", {}, {}, store_missing) is None
        monkeypatch.setattr(step4, "resolve_destination_folder", lambda *a, **k: ("_Unrouted", "none"))
        assert step4._settled_without_inbox_copy({"status": "paid"}, "Invoices/Inbox/x/a.pdf",
                                                 "Invoices", {}, {}, store) is None

    def test_missing_inbox_copy_consults_the_settled_check_before_raising(self):
        src = (AP / "step4_file.py").read_text()
        block = src.split("if not pdf_path:")[1].split("raise FileNotFoundError(")[0]
        assert "_settled_without_inbox_copy(" in block and "continue" in block


def test_dedup_closes_duplicate_tickets_instead_of_deleting_them():
    src = (ROOT / "scripts" / "dedup-cleanup.py").read_text()
    assert "DELETE FROM incident_tracker" not in src
    assert "status='CLOSED'" in src and "Duplicate of #" in src
