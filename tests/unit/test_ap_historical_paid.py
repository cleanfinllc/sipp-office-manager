"""`paid` is a terminal AP status, written only by an explicit backfill.

Vendor invoices relayed through an internal Google Group never carried the
intake label, so ap_db never saw them; they were paid by hand months ago
(Bright Line Electric #4778 for Westbrook, received 2026-03-30, paid by
check in May). Labelling them now would queue settled bills for approval.
`--historical-paid-days N` flags rows older than N days at intake; step2
parses them and lands them as `paid`; step4 files the PDF and keeps `paid`.
Never on a scheduled run.
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
    return _load("ap_step1_under_test", AP / "step1_fetch.py")


@pytest.fixture(scope="module")
def step2():
    return _load("ap_step2_under_test", AP / "step2_parse.py")


@pytest.fixture(scope="module")
def step4():
    return _load("ap_step4_under_test", AP / "step4_file.py")


NOW = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)


class _Row(dict):
    def keys(self):
        return super().keys()


# ── step1: the rule is opt-in and never guesses ─────────────────────────────

class TestIsHistorical:
    def test_scheduled_run_never_flags(self, step1):
        old = (NOW - timedelta(days=400)).isoformat()
        assert step1._is_historical(old, None, now=NOW) is False

    def test_older_than_window_is_historical(self, step1):
        assert step1._is_historical((NOW - timedelta(days=61)).isoformat(), 60, now=NOW) is True

    def test_inside_window_is_not(self, step1):
        assert step1._is_historical((NOW - timedelta(days=59)).isoformat(), 60, now=NOW) is False

    def test_bright_line_westbrook_invoice(self, step1):
        """Received 2026-03-30 18:42 PT, scanned 2026-11-09: historical at 60d."""
        assert step1._is_historical("2026-03-31T01:42:33+00:00", 60, now=NOW) is True

    def test_rfc2822_and_z_suffix_dates_parse(self, step1):
        assert step1._is_historical("Mon, 30 Mar 2026 18:42:33 -0700", 60, now=NOW) is True
        assert step1._is_historical("2026-03-31T01:42:33Z", 60, now=NOW) is True

    def test_unparseable_date_is_never_paid(self, step1):
        assert step1._is_historical("yesterday-ish", 60, now=NOW) is False
        assert step1._is_historical(None, 60, now=NOW) is False

    def test_fetch_insert_carries_the_flag(self, step1):
        src = (AP / "step1_fetch.py").read_text()
        assert "historical_days: int | None = None" in src
        assert "classification, fetched_at, historical," in src


# ── step2: historical lands as paid, with the record complete ───────────────

class TestPostParseStatus:
    def test_ordinary_row_queues_for_approval(self, step2):
        row = _Row(historical=False, email_received_at="2026-11-07T10:00:00+00:00")
        assert step2._post_parse_status(row, now=NOW) == ("pending_approval", None, None)

    def test_row_without_the_column_queues_for_approval(self, step2):
        assert step2._post_parse_status(_Row(), now=NOW)[0] == "pending_approval"

    def test_historical_row_is_paid_with_stamp_and_note(self, step2):
        row = _Row(historical=True, email_received_at="2026-03-31T01:42:33+00:00")
        status, paid_at, note = step2._post_parse_status(row, now=NOW)
        assert status == "paid"
        assert paid_at == NOW.isoformat()
        assert "2026-03-31" in note and "not queued" in note

    def test_historical_rows_take_the_paid_update(self, step2):
        """Two literal UPDATEs, not one parameterised status: every existing
        fake decides ok/error by reading 'pending_approval' in the SQL."""
        src = (AP / "step2_parse.py").read_text()
        block = src.split("new_status, paid_at, note = _post_parse_status(row)")[1]
        block = block.split("parsed_count += 1")[0]
        assert "status            = 'paid'," in block
        assert "paid_at           = COALESCE(paid_at, ?)," in block
        assert "status            = 'pending_approval'," in block


# ── step4: paid rows are filed for the record and stay paid ────────────────

class TestFiling:
    def test_paid_stays_paid_whatever_the_folder(self, step4):
        assert step4._status_after_filing("paid", "Bright Line Electric") == "paid"
        assert step4._status_after_filing("paid", "_Unrouted") == "paid"

    def test_approved_rows_are_unchanged(self, step4):
        assert step4._status_after_filing("approved", "Vendor") == "filed"
        assert step4._status_after_filing("approved", "_Unrouted") == "unrouted"

    def test_select_includes_unfiled_paid_rows(self):
        src = (AP / "step4_file.py").read_text()
        assert src.count("(status = 'paid' AND filed_path IS NULL)") == 2


# ── wiring: runner, wrapper, dashboard, schema ──────────────────────────────

def test_runner_defines_the_flag_and_passes_it_to_fetch():
    src = (AP / "run-ap-checker.py").read_text()
    assert '"--historical-paid-days"' in src
    assert "historical_days=args.historical_paid_days" in src


def test_wrapper_emits_the_flag_the_runner_defines():
    from agents.ap_checker import APCheckerAgent
    agent = APCheckerAgent.__new__(APCheckerAgent)
    agent.config = {"default_args": []}
    agent.script_path = ROOT / "modules" / "ap-checker" / "scripts" / "run-ap-checker.py"
    args = agent.build_args({"--historical-paid-days": "60", "--no-summary": True})
    assert "--historical-paid-days" in args
    assert args[args.index("--historical-paid-days") + 1] == "60"
    assert "--historical-paid-days" not in agent.build_args({})


def test_dashboard_treats_paid_as_terminal():
    ap_py = (ROOT / "dashboard" / "blueprints" / "ap.py").read_text()
    # Was pinned as a hand-typed SQL list; the lists are now derived from
    # _common's status sets (D6), so assert the semantics and the derivation.
    import _common
    assert {"filed", "unrouted", "dismissed", "paid", "deleted"} <= set(_common.TERMINAL_STATUSES)
    assert "review" not in _common.OPEN_STATUSES
    assert not {"paid", "deleted", "filed", "unrouted", "dismissed"} & set(_common.OPEN_STATUSES)
    assert "WHERE status IN {sql_in(OPEN_STATUSES)}" in ap_py
    assert "_TERMINAL = set(TERMINAL_STATUSES)" in ap_py
    html = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()
    assert "paid:             ['ap-green',  'Paid']" in html
    assert "!['filed', 'dismissed', 'paid', 'deleted'].includes(inv.status)" in html


def test_schema_and_migration_agree():
    ddl = (ROOT / "db" / "schema_postgres.sql").read_text()
    assert "historical           BOOLEAN NOT NULL DEFAULT FALSE" in ddl
    assert "paid_at              TEXT" in ddl
    mig = (ROOT / "migrations" / "ap_db" / "versions" / "0004_historical_paid.py").read_text()
    assert "ADD COLUMN IF NOT EXISTS historical BOOLEAN NOT NULL DEFAULT FALSE" in mig
    assert "ADD COLUMN IF NOT EXISTS paid_at TEXT" in mig
    assert 'down_revision = "0003_rename_project_co"' in mig
