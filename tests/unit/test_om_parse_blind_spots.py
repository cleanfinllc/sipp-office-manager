"""WS4 — O&M step 1: telemetry in, tickets out.

Each test pins one blind spot found in AGENT_HARDENING_PLAN.md WS4 and fails on
the code before the fix. They run the REAL script functions against an in-memory
SQLite database (the script's SQL is `?`-parameterised and portable except the
two PG-only casts, which these paths do not reach) and a fake mail provider;
nothing touches Postgres, AlsoEnergy or Gmail.
"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "modules" / "om-manager"))

from core.incident_state import IllegalTransition, transition  # noqa: E402
from core.providers.monitoring import alsoenergy_client as client  # noqa: E402
from core.providers.monitoring.errors import ProviderUnavailable  # noqa: E402
from core.run_health import RunHealth  # noqa: E402
from tests.support.aio import run_coro, run_in_thread


def _load(name: str, path: Path):
    if sys.modules.get(name):
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


parse = _load("parse_alsoenergy", REPO_ROOT / "modules/om-manager/scripts/1-parse-alsoEnergy.py")
triage = _load("om_triage_ws4", REPO_ROOT / "modules/om-manager/scripts/2-triage.py")

SCHEMA = """
CREATE TABLE incident_tracker (
    incident_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ae_site_name TEXT, ae_inverter_name TEXT, site_id INTEGER, inverter_id INTEGER,
    ae_alert_id TEXT, ae_site_numeric_id TEXT, ae_hardware_numeric_id TEXT,
    ae_device_type TEXT, device_type TEXT, fault_type TEXT, fault_details TEXT,
    detected_at TEXT, duration_at_detection TEXT, status TEXT NOT NULL DEFAULT 'MONITORING',
    priority TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT,
    closed_at TEXT, ae_normal_at TEXT, vendor_id INTEGER, dispatch_email_sent_at TEXT,
    vendor_confirmed INTEGER DEFAULT 0, origin TEXT DEFAULT 'alsoenergy', notes TEXT,
    gmail_thread_id TEXT, work_category TEXT, escalation_draft_created INTEGER DEFAULT 0, local_site_avg_pct REAL);
CREATE TABLE inverter_registry (
    inverter_id INTEGER PRIMARY KEY, site_id INTEGER, ae_site_name TEXT,
    ae_inverter_name TEXT, rated_kw REAL, last_cf_status TEXT);
CREATE TABLE inverter_cf_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT, inverter_id INTEGER, report_date TEXT,
    cf_pct REAL, status TEXT, source TEXT, ae_site_name TEXT, ae_inverter_name TEXT);
CREATE TABLE om_scan_log (scan_id INTEGER PRIMARY KEY AUTOINCREMENT, source_type TEXT,
    source_id TEXT, subject TEXT, result TEXT, incident_id INTEGER, notes TEXT);
CREATE TABLE vendor_contacts (vendor_id INTEGER PRIMARY KEY, dispatch_email TEXT, company_name TEXT);
CREATE TABLE dispatch_log (log_id INTEGER PRIMARY KEY AUTOINCREMENT, incident_id INTEGER,
    action TEXT, mode TEXT, to_email TEXT, subject TEXT, notes TEXT, status TEXT,
    gmail_message_id TEXT, gmail_draft_id TEXT, ticket_id TEXT, sent_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE cf_daily_summary (ae_site_name TEXT, report_date TEXT, avg_cf_pct REAL,
    max_cf_pct REAL, min_cf_pct REAL, sun_hours REAL, inverter_count INTEGER,
    source_file TEXT, energy_kwh REAL, inverters_reporting INTEGER,
    UNIQUE(ae_site_name, report_date));
"""

SITE = "Hartley Test Solar"
INV = "SMA CORE-1 62kW - Inv 1"
D0 = "2026-11-09"


class Conn:
    """sqlite3 with dict rows; commit/rollback are counted."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None,
                                  check_same_thread=False)  # run_in_thread
        self.db.row_factory = lambda cur, row: {d[0]: row[i] for i, d in enumerate(cur.description)}
        self.db.executescript(SCHEMA)
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def execute(self, sql, params=()):
        return self.db.execute(sql, tuple(params))

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


@pytest.fixture
def conn(monkeypatch):
    c = Conn()
    c.db.execute("INSERT INTO inverter_registry VALUES (1, 10, ?, ?, 62.0, NULL)", (SITE, INV))
    monkeypatch.setattr(parse, "_LLM_OK", False)
    monkeypatch.setattr(parse, "_SITE_AVG_COL_EXISTS", True)
    parse.HEALTH.__init__("om-parse")
    parse._THRESHOLDS.clear()
    return c


def _ticket(conn, **kw):
    row = dict(ae_site_name=SITE, ae_inverter_name=INV, inverter_id=1, status="MONITORING",
               priority="HIGH_PRIORITY", fault_type="Non-Working", fault_details="CF~0",
               detected_at="2026-11-01T00:00:00")
    row.update(kw)
    cols = ", ".join(row)
    cur = conn.execute(f"INSERT INTO incident_tracker ({cols}) VALUES ({', '.join('?' * len(row))})",
                       list(row.values()))
    return cur.lastrowid


def _get(conn, iid):
    return conn.execute("SELECT * FROM incident_tracker WHERE incident_id=?", (iid,)).fetchone()


def _cf_rows(conn, statuses, end=D0, cf=None):
    """Prior days ending the day BEFORE ``end``; statuses listed oldest->newest."""
    d_end = date.fromisoformat(end)
    for i, st in enumerate(reversed(statuses)):
        d = d_end - timedelta(days=i + 1)
        conn.execute(
            "INSERT INTO inverter_cf_daily (inverter_id, report_date, cf_pct, status, source) "
            "VALUES (1, ?, ?, ?, 'api')",
            (d.isoformat(), None if st == "unknown" else (cf if cf is not None else 20.0), st))


def _reading(status="normal", cf=21.0):
    return {"ae_site_name": SITE, "ae_inverter_name": INV, "cf_pct": cf,
            "status": status, "site_avg_cf_pct": 22.0}


# ── D8: core.incident_state.transition ──────────────────────────────────────

class TestTransition:
    def test_alert_cleared_sets_and_alert_seen_clears_ae_normal_at(self, conn):
        iid = _ticket(conn)
        transition(conn, {"incident_id": iid}, "alert_cleared", at="2026-11-09T01:00:00")
        assert _get(conn, iid)["ae_normal_at"] == "2026-11-09T01:00:00"
        transition(conn, {"incident_id": iid}, "alert_seen")
        assert _get(conn, iid)["ae_normal_at"] is None

    def test_first_alert_cleared_wins(self, conn):
        iid = _ticket(conn)
        transition(conn, {"incident_id": iid}, "alert_cleared", at="2026-11-08T00:00:00")
        transition(conn, {"incident_id": iid}, "alert_cleared", at="2026-11-09T00:00:00")
        assert _get(conn, iid)["ae_normal_at"] == "2026-11-08T00:00:00"

    def test_auto_close_stamps_closed_at_and_is_refused_once_dispatched(self, conn):
        a = _ticket(conn, status="MONITORING")
        transition(conn, {"incident_id": a}, "auto_close", note="n")
        row = _get(conn, a)
        assert row["status"] == "CLOSED" and row["closed_at"]
        b = _ticket(conn, status="DISPATCHED")
        with pytest.raises(IllegalTransition):
            transition(conn, {"incident_id": b}, "auto_close")
        assert _get(conn, b)["status"] == "DISPATCHED"

    def test_closed_ticket_accepts_no_event(self, conn):
        a = _ticket(conn, status="CLOSED")
        with pytest.raises(IllegalTransition):
            transition(conn, {"incident_id": a}, "alert_seen")

    def test_pending_closeout_reopens_where_it_came_from(self, conn):
        dispatched = _ticket(conn, status="PENDING_CLOSEOUT", ae_normal_at="x",
                             dispatch_email_sent_at="2026-11-05T00:00:00")
        never = _ticket(conn, status="PENDING_CLOSEOUT", ae_normal_at="x")
        transition(conn, {"incident_id": dispatched}, "cf_fault")
        transition(conn, {"incident_id": never}, "cf_fault")
        assert _get(conn, dispatched)["status"] == "DISPATCHED"
        assert _get(conn, never)["status"] == "MONITORING"
        assert _get(conn, dispatched)["ae_normal_at"] is None


# ── item 1: failed alert fetch must not read as "cleared" ───────────────────

def _run_alerts(monkeypatch, conn, alerts):
    async def _fetch(u, p):
        return alerts, 1.0
    monkeypatch.setattr(parse, "_AE_LIB_OK", True)
    monkeypatch.setattr(parse, "_load_ae_credentials", lambda cfg: ("u", "p"))
    monkeypatch.setattr(parse, "fetch_open_alerts", _fetch)
    monkeypatch.setattr(parse, "_SITE_NAMES", {101: "Site One", 102: "Site Two"})
    run_in_thread(parse.process_alerts_api, conn, {}, False)


class TestAlertReconcile:
    def _two_alert_tickets(self, conn):
        a = _ticket(conn, ae_site_name="Site One", ae_inverter_name="Inv A", inverter_id=None,
                    ae_alert_id="A1", ae_site_numeric_id="101", priority="BATCH")
        b = _ticket(conn, ae_site_name="Site Two", ae_inverter_name="Inv B", inverter_id=None,
                    ae_alert_id="A2", ae_site_numeric_id="102", priority="BATCH")
        return a, b

    def test_a_failed_site_is_not_reconciled_but_an_answering_site_is(self, conn, monkeypatch):
        a, b = self._two_alert_tickets(conn)
        alerts = client.OpenAlerts([], ok_sites={101}, failed_sites={102: "HTTP 500"})
        _run_alerts(monkeypatch, conn, alerts)
        assert _get(conn, a)["ae_normal_at"] is not None, "site 101 answered with no alerts: cleared"
        assert _get(conn, b)["ae_normal_at"] is None, \
            "site 102 could not be asked; its alert is UNKNOWN, not cleared"
        assert parse.HEALTH.exit_code() == 2

    def test_reseen_alert_clears_a_stale_ae_normal_at(self, conn, monkeypatch):
        a, _b = self._two_alert_tickets(conn)
        conn.execute("UPDATE incident_tracker SET ae_normal_at='2026-11-01T00:00:00' "
                     "WHERE incident_id=?", (a,))
        row = {"site_id": 101, "site_name": "Site One", "alert_id": "A1", "alert_code": 418,
               "alert_description": "AFCI", "device_id": "9", "device_description": "Inv A",
               "fired_at": "2026-11-09T00:00:00+00:00", "duration_hrs": 5.0,
               "acknowledged": False, "alert_impact": 0}
        _run_alerts(monkeypatch, conn, client.OpenAlerts([row], ok_sites={101, 102}))
        assert _get(conn, a)["ae_normal_at"] is None

    def test_plain_list_only_proves_the_sites_that_returned_alerts(self, conn, monkeypatch):
        """An older client returns a bare list: nothing may be called cleared for
        a site that returned no row."""
        a, b = self._two_alert_tickets(conn)
        _run_alerts(monkeypatch, conn, [])
        assert _get(conn, a)["ae_normal_at"] is None
        assert _get(conn, b)["ae_normal_at"] is None


# ── item 2: a blind step 1 exits 2, after the commit ────────────────────────

class TestRunHealth:
    def test_fetch_open_alerts_raising_is_degraded(self, conn, monkeypatch):
        async def _boom(u, p):
            raise ProviderUnavailable("all sites failed")
        monkeypatch.setattr(parse, "_AE_LIB_OK", True)
        monkeypatch.setattr(parse, "_load_ae_credentials", lambda cfg: ("u", "p"))
        monkeypatch.setattr(parse, "fetch_open_alerts", _boom)
        run_in_thread(parse.process_alerts_api, conn, {}, False)
        assert parse.HEALTH.exit_code() == 2

    def test_missing_credentials_is_degraded(self, conn, monkeypatch):
        def _no(cfg):
            raise RuntimeError("AlsoEnergy credentials not found")
        monkeypatch.setattr(parse, "_AE_LIB_OK", True)
        monkeypatch.setattr(parse, "_load_ae_credentials", _no)
        run_in_thread(parse.process_alerts_api, conn, {}, False)
        assert parse.HEALTH.exit_code() == 2

    def test_a_date_with_neither_api_nor_brief_is_degraded(self, conn, monkeypatch):
        monkeypatch.setattr(parse, "_api_rows_exist", lambda c, d: False)
        monkeypatch.setattr(parse, "process_cf_api",
                            lambda *a, **k: {"ok": False, "error": "401"})
        monkeypatch.setattr(parse, "_process_brief_for_date", lambda *a, **k: False)
        run_in_thread(parse._run_cf_for_date, conn, {}, None, D0, False)
        assert parse.HEALTH.exit_code() == 2

    def test_main_exits_with_the_health_code_after_committing(self, conn, monkeypatch):
        calls = []
        monkeypatch.setattr(sys, "argv", ["1-parse", "--days", "2"])
        monkeypatch.setattr(parse, "load_config", lambda: {
            "email": {"streams": {}}, "alerts_data_source": "api", "cf_data_source": "api",
            "thresholds": {"normal_days_to_close": 2}})
        monkeypatch.setattr(parse, "get_gmail_service", lambda cfg: None)
        monkeypatch.setattr(parse, "open_db", lambda: conn)
        monkeypatch.setattr(parse, "process_alerts_api",
                            lambda c, cfg, dry: (calls.append(("alerts", conn.commits)),
                                                 parse.HEALTH.degraded("blind")))
        monkeypatch.setattr(parse, "_tenant_today", lambda: date(2026, 11, 10))

        def _cf(c, cfg, svc, d, dry, force=False):
            calls.append(("cf", d, conn.commits))
            if d == "2026-11-08":
                raise RuntimeError("boom")
            return {"status": "api_ok"}
        monkeypatch.setattr(parse, "_run_cf_for_date", _cf)
        rc = parse.main()
        assert rc == 2
        assert conn.commits >= 3, "alerts pass + each completed date + final save"
        assert conn.rollbacks == 1, "the failed date is rolled back, not allowed to poison the rest"
        assert [c[1] for c in calls if c[0] == "cf"] == ["2026-11-08", "2026-11-09"], \
            "the failed date must not stop the next date; oldest first"
        assert conn.closed


# ── item 3 / 7: Normal CF and ticket lifecycle ──────────────────────────────

class TestNormalCfLifecycle:
    def test_alert_raised_ticket_stays_open_on_a_normal_reading(self, conn):
        """AFCI arc-fault 418: fire-safety-critical, can read Normal CF while live."""
        iid = _ticket(conn, ae_alert_id="1600874", fault_type="AFCI arc fault",
                      priority="HIGH_PRIORITY")
        _cf_rows(conn, ["normal", "normal", "normal"])
        out = parse.apply_cf_incident_lifecycle(conn, _reading(), D0)
        row = _get(conn, iid)
        assert row["status"] == "MONITORING" and row["closed_at"] is None
        assert row["ae_normal_at"] is None, \
            "CF normal must not stamp ae_normal_at on an alert ticket: triage would auto-close it"
        assert out["closeout"] == 0

    def test_cf_ticket_closes_only_after_n_consecutive_normal_days(self, conn):
        iid = _ticket(conn)
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0)       # no prior rows
        assert _get(conn, iid)["status"] == "MONITORING"
        _cf_rows(conn, ["normal"])                                      # yesterday normal -> 2 days
        out = parse.apply_cf_incident_lifecycle(conn, _reading(), D0)
        row = _get(conn, iid)
        assert row["status"] == "CLOSED" and row["closed_at"], "closed_at must be stamped"
        assert out["closeout"] == 1

    def test_a_gap_day_breaks_the_run(self, conn):
        iid = _ticket(conn)
        conn.execute("INSERT INTO inverter_cf_daily (inverter_id, report_date, cf_pct, status, source) "
                     "VALUES (1, '2026-11-07', 20, 'normal', 'api')")   # 11-08 missing
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0)
        assert _get(conn, iid)["status"] == "MONITORING"

    def test_a_faulty_yesterday_breaks_the_run(self, conn):
        iid = _ticket(conn)
        _cf_rows(conn, ["normal", "non-working"])
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0)
        assert _get(conn, iid)["status"] == "MONITORING"

    def test_threshold_is_configurable(self, conn):
        iid = _ticket(conn)
        parse._THRESHOLDS["normal_days_to_close"] = 3
        _cf_rows(conn, ["normal"])
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0)
        assert _get(conn, iid)["status"] == "MONITORING"
        conn.execute("INSERT INTO inverter_cf_daily (inverter_id, report_date, cf_pct, status, source) "
                     "VALUES (1, '2026-11-07', 20, 'normal', 'api')")
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0)
        assert _get(conn, iid)["status"] == "CLOSED"

    def test_batch_queue_ticket_whose_inverter_recovered_closes(self, conn):
        iid = _ticket(conn, status="BATCH_QUEUE", priority="BATCH", fault_type="Underperforming")
        _cf_rows(conn, ["normal"])
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0)
        assert _get(conn, iid)["status"] == "CLOSED"

    def test_pending_closeout_that_fails_again_reopens_and_loses_ae_normal_at(self, conn):
        iid = _ticket(conn, status="PENDING_CLOSEOUT", ae_normal_at="2026-11-08T00:00:00",
                      dispatch_email_sent_at="2026-11-02T00:00:00")
        parse.apply_cf_incident_lifecycle(conn, _reading("non-working", 0.0), D0)
        row = _get(conn, iid)
        assert row["status"] == "DISPATCHED"
        assert row["ae_normal_at"] is None

    def test_nonworking_reading_clears_a_stale_ae_normal_at(self, conn):
        """Production had an open ticket with ae_normal_at set on a non-working inverter."""
        iid = _ticket(conn, ae_normal_at="2026-11-05T00:00:00")
        parse.apply_cf_incident_lifecycle(conn, _reading("non-working", 0.0), D0)
        assert _get(conn, iid)["ae_normal_at"] is None


class TestTriageAutoClose:
    def _run(self, conn):
        triage.check_closeout_conditions(conn)

    def test_cleared_api_alert_with_a_priority_auto_closes(self, conn):
        iid = _ticket(conn, ae_alert_id="A1", priority="HIGH_PRIORITY",
                      ae_normal_at="2026-11-09T00:00:00", inverter_id=None)
        self._run(conn)
        row = _get(conn, iid)
        assert row["status"] == "CLOSED" and row["closed_at"]

    def test_cleared_alert_in_batch_queue_auto_closes(self, conn):
        iid = _ticket(conn, ae_alert_id="A1", priority="BATCH", status="BATCH_QUEUE",
                      ae_normal_at="2026-11-09T00:00:00", inverter_id=None)
        self._run(conn)
        assert _get(conn, iid)["status"] == "CLOSED"

    def test_stale_ae_normal_at_does_not_close_a_faulty_inverter(self, conn):
        conn.execute("UPDATE inverter_registry SET last_cf_status='non-working' WHERE inverter_id=1")
        iid = _ticket(conn, ae_alert_id="A1", priority="HIGH_PRIORITY",
                      ae_normal_at="2026-11-09T00:00:00")
        self._run(conn)
        assert _get(conn, iid)["status"] == "MONITORING"

    def test_dispatched_ticket_is_never_auto_closed(self, conn):
        iid = _ticket(conn, ae_alert_id="A1", status="DISPATCHED",
                      ae_normal_at="2026-11-09T00:00:00")
        self._run(conn)
        assert _get(conn, iid)["status"] == "DISPATCHED"


# ── item 6: a mail failure on one draft must not lose the day ───────────────

class _Provider:
    def __init__(self, fail):
        self.fail = fail
        self.drafts = []

    def create_draft(self, **kw):
        if self.fail:
            raise RuntimeError("503 backendError")
        self.drafts.append(kw)
        return SimpleNamespace(draft_id="d1", message_id="m1")

    def find_draft(self, subject):
        return None


class TestCloseoutDraft:
    def _dispatched(self, conn):
        conn.execute("INSERT INTO vendor_contacts VALUES (5, 'vendor@example.test', 'V')")
        return _ticket(conn, status="DISPATCHED", vendor_id=5,
                       dispatch_email_sent_at="2026-11-02T00:00:00")

    def test_gmail_failure_is_recorded_not_raised_and_the_ticket_still_moves(self, conn):
        iid = self._dispatched(conn)
        out = parse.apply_cf_incident_lifecycle(conn, _reading(), D0, gmail_service=_Provider(fail=True))
        assert _get(conn, iid)["status"] == "PENDING_CLOSEOUT"
        assert parse.HEALTH.side_effect_failures and parse.HEALTH.exit_code() == 2
        assert out["normal"] == 1

    def test_a_failed_attempt_does_not_block_the_retry(self, conn):
        iid = self._dispatched(conn)
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0, gmail_service=_Provider(fail=True))
        good = _Provider(fail=False)
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0, gmail_service=good)
        assert len(good.drafts) == 1
        assert parse._already_has_closeout_draft(conn, iid)

    def test_a_second_run_does_not_create_a_second_draft(self, conn):
        self._dispatched(conn)
        good = _Provider(fail=False)
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0, gmail_service=good)
        parse.apply_cf_incident_lifecycle(conn, _reading(), D0, gmail_service=good)
        assert len(good.drafts) == 1


class TestCatchUpDates:
    def test_every_date_since_the_last_api_row_oldest_first(self, conn):
        conn.execute("INSERT INTO inverter_cf_daily (inverter_id, report_date, source) "
                     "VALUES (1, '2026-11-05', 'api')")
        got = parse._dates_to_fetch(conn, date(2026, 11, 10), 1)
        assert [d.isoformat() for d in got] == [
            "2026-11-06", "2026-11-07", "2026-11-08", "2026-11-09"]

    def test_catch_up_is_bounded_at_seven_days(self, conn):
        conn.execute("INSERT INTO inverter_cf_daily (inverter_id, report_date, source) "
                     "VALUES (1, '2026-09-01', 'api')")
        got = parse._dates_to_fetch(conn, date(2026, 11, 10), 1)
        assert len(got) == 7 and got[-1] == date(2026, 11, 9) and got == sorted(got)

    def test_no_history_means_just_the_days_window(self, conn):
        got = parse._dates_to_fetch(conn, date(2026, 11, 10), 2)
        assert got == [date(2026, 11, 8), date(2026, 11, 9)]

    def test_a_partial_day_in_the_window_is_fetched_again(self, conn, monkeypatch):
        """A day AlsoEnergy served for only some sites is retried by later runs,
        not left partial because a newer API row exists."""
        conn.execute("INSERT INTO inverter_cf_daily (inverter_id, report_date, source) "
                     "VALUES (1, '2026-11-09', 'api')")
        partial = {"2026-11-05", "2026-11-07"}
        monkeypatch.setattr(parse, "_sites_without_api_rows",
                            lambda c, d: ["Pine Hollow"] if d in partial else [])
        got = parse._dates_to_fetch(conn, date(2026, 11, 10), 1)
        assert [d.isoformat() for d in got] == ["2026-11-05", "2026-11-07", "2026-11-09"]

    def test_a_partial_day_older_than_the_window_is_left_alone(self, conn, monkeypatch):
        conn.execute("INSERT INTO inverter_cf_daily (inverter_id, report_date, source) "
                     "VALUES (1, '2026-11-09', 'api')")
        monkeypatch.setattr(parse, "_sites_without_api_rows",
                            lambda c, d: ["Pine Hollow"] if d == "2026-11-02" else [])
        got = parse._dates_to_fetch(conn, date(2026, 11, 10), 1)
        assert [d.isoformat() for d in got] == ["2026-11-09"]


# ── item 5: partial CF is partial; summary persists coverage ────────────────

def _inv(hw, site_id, rated=62.0, name="Inv 1"):
    return {"hardwareId": hw, "siteId": site_id, "name": name, "ratedKw": rated,
            "energyField": "KWh", "deviceType": "Inverter"}


class TestPartialCf:
    def _prime(self, monkeypatch, conn, inverters, hourly):
        monkeypatch.setattr(parse, "_AE_LIB_OK", True)
        monkeypatch.setattr(parse, "_load_ae_credentials", lambda cfg: ("u", "p"))
        monkeypatch.setattr(parse, "_SITE_NAMES", {1: SITE, 2: "Other Site"})
        monkeypatch.setattr(parse, "SITE_NAMES_FOR_CF", None, raising=False)
        monkeypatch.setattr("lib.cf_report_lib.SITE_NAMES", {1: SITE, 2: "Other Site"})

        async def _fetch(date_str, u, p, **kw):
            return inverters, hourly, 0.1
        monkeypatch.setattr(parse, "fetch_hourly_cf", _fetch)
        monkeypatch.setattr(parse, "ingest_inverter_day",
                            lambda *a, **k: {"updated": 0, "no_match": 0, "unknown": 0})
        conn.execute("INSERT INTO inverter_registry VALUES (2, 11, 'Other Site', 'Inv 1', 50, NULL)")

    def test_a_site_missing_from_the_result_is_returned_and_degrades_the_run(self, conn, monkeypatch):
        invs = client.InverterList([_inv(11, 1)], failed_sites={2: "ProviderUnavailable: HTTP 503"})
        hourly = {11: [None] * 6 + [40.0] * 6 + [None] * 12}
        self._prime(monkeypatch, conn, invs, hourly)
        cfg = {"thresholds": {"sun_hours_productive_cf_threshold_pct": 1.0}}
        res = run_in_thread(parse.process_cf_api, conn, cfg, D0, False)
        assert res["ok"] and res["partial"] and res["missing_sites"] == ["Other Site"]
        monkeypatch.setattr(parse, "_api_rows_exist", lambda c, d: False)
        monkeypatch.setattr(parse, "process_cf_api", lambda *a, **k: res)
        run_in_thread(parse._run_cf_for_date, conn, cfg, None, D0, False)
        assert parse.HEALTH.exit_code() == 2

    def test_summary_row_persists_energy_and_reporting_count(self, conn, monkeypatch):
        invs = client.InverterList([_inv(11, 1)])
        hourly = {11: [None] * 6 + [40.0] * 6 + [None] * 12}
        self._prime(monkeypatch, conn, invs, hourly)
        run_in_thread(parse.process_cf_api, conn, {"thresholds": {"sun_hours_productive_cf_threshold_pct": 1.0}},
                             D0, False)
        row = conn.execute("SELECT * FROM cf_daily_summary WHERE ae_site_name=?", (SITE,)).fetchone()
        assert row["inverters_reporting"] == 1
        assert row["energy_kwh"] == pytest.approx(6 * 40.0 * 62.0 / 100.0, rel=1e-3)

    def test_excel_writer_persists_the_same_columns(self, conn, monkeypatch):
        import io
        import openpyxl
        wb = openpyxl.Workbook()
        buf = io.BytesIO()
        wb.save(buf)
        monkeypatch.setattr(parse, "get_attachment_xlsx", lambda svc, mid: ("cf.xlsx", buf.getvalue()))
        monkeypatch.setattr(parse, "_compute_sun_hours", lambda wb, th: {
            SITE: {"avg_cf_pct": 20.0, "max_cf_pct": 30.0, "min_cf_pct": 1.0, "sun_hours": 9.0,
                   "inverter_count": 4, "energy_kwh": 321.5, "inverters_reporting": 3}})
        msg = SimpleNamespace(message_id="m", subject="Inverter Capacity Factors - 2026-11-09")
        parse.process_cf_excel(None, conn, msg, {"thresholds": {
            "sun_hours_productive_cf_threshold_pct": 1.0}}, False)
        row = conn.execute("SELECT * FROM cf_daily_summary").fetchone()
        assert row["energy_kwh"] == 321.5 and row["inverters_reporting"] == 3

    def test_per_site_gate_refetches_a_date_missing_a_site(self, conn, monkeypatch):
        monkeypatch.setattr(parse, "_SITE_NAMES", {1: SITE, 2: "Other Site"})
        conn.execute("INSERT INTO inverter_registry VALUES (2, 11, 'Other Site', 'Inv 1', 50, NULL)")
        conn.execute("INSERT INTO inverter_cf_daily (inverter_id, report_date, cf_pct, status, source, "
                     "ae_site_name) VALUES (1, ?, 20, 'normal', 'api', ?)", (D0, SITE))
        assert parse._api_rows_exist(conn, D0) is True
        assert parse._sites_without_api_rows(conn, D0) == ["Other Site"]
        fetched = []
        monkeypatch.setattr(parse, "process_cf_api",
                            lambda *a, **k: (fetched.append(1), {"ok": True, "missing_sites": []})[1])
        run_in_thread(parse._run_cf_for_date, conn, {}, None, D0, False)
        assert fetched, "a date with a missing site must be refetched, not skipped forever"


# ── item 8: a persistently UNKNOWN inverter becomes a ticket ────────────────

class TestNoData:
    def test_confirmation_days_of_unknown_opens_a_no_data_ticket(self, conn):
        _cf_rows(conn, ["unknown", "unknown"])
        out = parse.apply_cf_incident_lifecycle(conn, _reading("unknown", None), D0)
        row = conn.execute("SELECT * FROM incident_tracker WHERE fault_type='No Data'").fetchone()
        assert row and row["inverter_id"] == 1 and out["new"] == 1

    def test_two_unknown_days_are_still_a_comms_glitch(self, conn):
        _cf_rows(conn, ["normal", "unknown"])
        parse.apply_cf_incident_lifecycle(conn, _reading("unknown", None), D0)
        assert conn.execute("SELECT COUNT(*) AS n FROM incident_tracker").fetchone()["n"] == 0

    def test_an_open_ticket_is_not_duplicated(self, conn):
        _ticket(conn, fault_type="Non-Working")
        _cf_rows(conn, ["unknown", "unknown"])
        parse.apply_cf_incident_lifecycle(conn, _reading("unknown", None), D0)
        assert conn.execute("SELECT COUNT(*) AS n FROM incident_tracker").fetchone()["n"] == 1

    def test_registry_rated_kw_backs_up_a_missing_api_rating(self, conn, monkeypatch):
        monkeypatch.setattr(parse, "_SITE_NAMES", {1: SITE})
        look = parse._registry_rated_fallback(conn)
        assert look({"siteId": 1, "name": INV}) == 62.0
        assert look({"siteId": 1, "name": "Inv 99"}) is None

    def test_client_applies_the_fallback_before_binning(self, monkeypatch):
        seen = {}

        async def _tok(*a, **k):
            return "t"

        async def _noop(*a, **k):
            return None

        async def _disc(*a, **k):
            return client.InverterList([{"hardwareId": 7, "siteId": 1, "name": "Inv 1",
                                         "ratedKw": None, "energyField": "KWh"}])

        async def _bin(session, token, invs, d, tz):
            seen["rated"] = invs[0]["ratedKw"]
            return {7: [10.0] * 24}
        monkeypatch.setattr(client, "_ensure_valid_token", _tok)
        monkeypatch.setattr(client, "maybe_refresh_site_names", _noop)
        monkeypatch.setattr(client, "discover_inverters", _disc)
        monkeypatch.setattr(client, "query_bindata_hourly", _bin)
        run_coro(client.fetch_hourly_cf(D0, "u", "p", rated_fallback=lambda inv: 62.0))
        assert seen["rated"] == 62.0


# ── item 9: no fuzzy match onto a sibling ───────────────────────────────────

class TestRegistryMatch:
    def test_unregistered_inv_12_is_a_no_match_not_inv_1(self, conn):
        assert parse._find_registry_inverter(conn, SITE, "SMA CORE-1 62kW - Inv 12") is None
        res = parse.ingest_inverter_day(conn, D0, [{
            "ae_site_name": SITE, "ae_inverter_name": "SMA CORE-1 62kW - Inv 12",
            "cf_pct": 30.0, "status": "normal"}])
        assert res["no_match"] == 1 and res["updated"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM inverter_cf_daily").fetchone()["n"] == 0

    def test_exact_and_normalised_names_still_match(self, conn):
        assert parse._find_registry_inverter(conn, SITE, INV) == 1
        assert parse._find_registry_inverter(conn, SITE, INV.lower()) == 1
        assert parse._find_registry_inverter(conn, SITE, INV + " capacity (DC)") == 1


# ── item 10: the report date is the tenant's ────────────────────────────────

class TestTenantToday:
    def test_evening_pacific_run_in_a_utc_container_is_still_today(self, monkeypatch):
        monkeypatch.setattr("core.config_loader.get_config",
                            lambda name=None: {"timezone": "America/Los_Angeles"})
        now = datetime(2026, 11, 10, 3, 30, tzinfo=timezone.utc)      # 7:30 PM PST on the 9th
        assert parse._tenant_today(now) == date(2026, 11, 9)

    def test_unconfigured_timezone_falls_back_without_raising(self, monkeypatch):
        monkeypatch.setattr("core.config_loader.get_config", lambda name=None: {})
        assert isinstance(parse._tenant_today(), date)


# ── item 4 / D2: the client ─────────────────────────────────────────────────

class TestClient:
    def test_no_cache_and_a_failed_sites_refresh_raises(self, monkeypatch):
        async def _fail(*a, **k):
            raise OSError("dns")
        monkeypatch.setattr(client, "_SITE_NAMES_REAL", False)
        monkeypatch.setattr(client, "site_cache_age_days", lambda: float("inf"))
        monkeypatch.setattr(client, "refresh_site_names", _fail)
        with pytest.raises(ProviderUnavailable):
            run_coro(client.maybe_refresh_site_names(None, "u", "p"))

    def test_fetch_open_alerts_propagates_it(self, monkeypatch):
        async def _tok(*a, **k):
            return "t"

        async def _fail(*a, **k):
            raise ProviderUnavailable("no names")
        monkeypatch.setattr(client, "_ensure_valid_token", _tok)
        monkeypatch.setattr(client, "maybe_refresh_site_names", _fail)
        with pytest.raises(ProviderUnavailable):
            run_coro(client.fetch_open_alerts("u", "p"))

    def test_a_cached_real_name_set_survives_a_failed_refresh(self, monkeypatch):
        async def _fail(*a, **k):
            raise OSError("dns")
        monkeypatch.setattr(client, "_SITE_NAMES_REAL", True)
        monkeypatch.setattr(client, "site_cache_age_days", lambda: float("inf"))
        monkeypatch.setattr(client, "refresh_site_names", _fail)
        run_coro(client.maybe_refresh_site_names(None, "u", "p"))     # no raise

    def test_non_200_alerts_response_raises_instead_of_returning_empty(self):
        class _Resp:
            status = 500

            async def text(self):
                return "boom"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _Sess:
            def get(self, *a, **k):
                return _Resp()
        with pytest.raises(ProviderUnavailable):
            run_coro(client._fetch_site_alerts_raw(_Sess(), "t", 101))

    def test_partial_failure_is_a_value_and_total_failure_raises(self, monkeypatch):
        async def _tok(*a, **k):
            return "t"

        async def _noop(*a, **k):
            return None

        async def _site(session, token, sid):
            if sid == client.SITE_IDS[0]:
                raise ProviderUnavailable("503")
            return sid, []
        monkeypatch.setattr(client, "_ensure_valid_token", _tok)
        monkeypatch.setattr(client, "maybe_refresh_site_names", _noop)
        monkeypatch.setattr(client, "_fetch_site_alerts_raw", _site)
        alerts, _ = run_coro(client.fetch_open_alerts("u", "p"))
        assert client.SITE_IDS[0] in alerts.failed_sites
        assert client.SITE_IDS[0] not in alerts.ok_sites and len(alerts.ok_sites) == len(client.SITE_IDS) - 1

        async def _all(session, token, sid):
            raise ProviderUnavailable("503")
        monkeypatch.setattr(client, "_fetch_site_alerts_raw", _all)
        with pytest.raises(ProviderUnavailable):
            run_coro(client.fetch_open_alerts("u", "p"))

    def test_site_ids_follow_the_live_list(self, monkeypatch):
        monkeypatch.setattr(client, "SITE_IDS", list(client.SITE_IDS))
        monkeypatch.setattr(client, "SITE_NAMES", {5: "A", 9: "B"})
        monkeypatch.setattr(client, "_SITE_NAMES_REAL", True)
        client._sync_site_ids()
        assert client.SITE_IDS == [5, 9]
        monkeypatch.setattr(client, "_SITE_NAMES_REAL", False)
        monkeypatch.setattr(client, "SITE_NAMES", {1: "placeholder"})
        client._sync_site_ids()
        assert client.SITE_IDS == [5, 9], "placeholder names must never define the polled set"

    def test_discover_inverters_reports_failed_sites(self, monkeypatch):
        async def _hw(session, token, sid):
            if sid == 2:
                raise ProviderUnavailable("503")
            return sid, []
        monkeypatch.setattr(client, "SITE_IDS", [1, 2])
        monkeypatch.setattr(client, "fetch_site_hardware", _hw)
        monkeypatch.setattr(client, "_unwrap_device_list", lambda sid, d, dbg=False: d)
        invs = run_coro(client.discover_inverters(None, "t"))
        assert set(invs.failed_sites) == {2}

    def test_one_failed_bindata_batch_keeps_the_others(self, monkeypatch):
        async def _tok(*a, **k):
            return "t"

        async def _noop(*a, **k):
            return None

        async def _disc(*a, **k):
            return client.InverterList([
                {"hardwareId": 1, "siteId": 100, "name": "a", "ratedKw": 10, "energyField": "KWh"},
                {"hardwareId": 2, "siteId": 91006, "name": "b", "ratedKw": 10, "energyField": "KWh"}])

        async def _bin(session, token, invs, d, tz):
            if tz == "America/Denver":
                raise RuntimeError("BinData 500")
            return {i["hardwareId"]: [1.0] * 24 for i in invs}
        monkeypatch.setattr(client, "_ensure_valid_token", _tok)
        monkeypatch.setattr(client, "maybe_refresh_site_names", _noop)
        monkeypatch.setattr(client, "discover_inverters", _disc)
        monkeypatch.setattr(client, "query_bindata_hourly", _bin)
        # The site's timezone is pinned here, not read from the tenant's
        # ae-site-config: the test used to pass only where a real site
        # happened to be in the zone it named.
        monkeypatch.setattr(client, "_SITE_TZ", {91006: "America/Denver"})
        invs, hourly, _ = run_coro(client.fetch_hourly_cf(D0, "u", "p"))
        assert set(hourly) == {1} and 91006 in invs.failed_sites


# ── item 11: the emailed Run Log is not empty ───────────────────────────────

def test_run_log_file_receives_the_runners_log_lines(tmp_path):
    import logging
    runner = _load("om_runner_ws4", REPO_ROOT / "modules/om-manager/scripts/run-om-manager.py")
    path = runner.setup_logging({"paths": {"logs_dir": str(tmp_path)}})
    try:
        logging.info("pipeline marker line")
        for h in logging.getLogger().handlers:
            h.flush()
        assert "pipeline marker line" in Path(path).read_text(encoding="utf-8")
    finally:
        for h in list(logging.getLogger().handlers):
            if getattr(h, "_om_run_log", False):
                logging.getLogger().removeHandler(h)
                h.close()


def test_run_step_streams_child_output_into_the_run_log(tmp_path):
    runner = _load("om_runner_ws4", REPO_ROOT / "modules/om-manager/scripts/run-om-manager.py")
    log = tmp_path / "run.log"
    log.write_text("")
    runner._RUN_LOG_PATH = str(log)
    script = tmp_path / "9-step.py"
    script.write_text("print('child said hello')\n")
    runner.SCRIPT_DIR = str(tmp_path)
    try:
        assert runner.run_step("9-step.py", "demo", [], False) == 0
    finally:
        runner._RUN_LOG_PATH = None
    assert "child said hello" in log.read_text()


def test_health_object_is_a_runhealth():
    assert isinstance(parse.HEALTH, RunHealth)
