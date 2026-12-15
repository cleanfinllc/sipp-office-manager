"""A3 correlation must never suppress a dead site.

NVSD Hartley Westbrook MS: all four inverters produced 0 kWh every day from
2026-10-26 to 2026-11-09. The CF feed raised four HIGH_PRIORITY tickets, and
triage Check 5 classified "100% of 4 inverters dropped 100% uniformly" as a
weather transient every morning, demoting them to BATCH before dispatch ran.
Fourteen days, no truck roll, thirteen identical notes per ticket.

Two rules now override suppression, pinned here:

1. A majority of a site's inverters at ~0% CF is a catastrophic failure and is
   ``site_outage`` on the day it is seen — no confirmation window.
2. A uniform partial drop that persists past ``max_transient_days`` is also
   ``site_outage``: weather does not last three days.

The functional half drives the real ``run_correlation_check`` against a fake
connection shaped like the production rows, and asserts on the SQL it issues.
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from core.monitoring.correlation import classify_site_drop

REPO_ROOT = Path(__file__).resolve().parents[2]
_TRIAGE = REPO_ROOT / "modules" / "om-manager" / "scripts" / "2-triage.py"

TODAY = date(2026, 11, 9)


# ── Rule 1: dead site is an outage immediately ──────────────────────────────

class TestDeadSiteIsImmediateOutage:
    def test_all_inverters_at_zero_cf_day_one(self):
        """Westbrook on 2026-10-26: 4/4 at 0% CF, ticket age 0 days."""
        r = classify_site_drop("Westbrook", TODAY, 4, 4, uniform_drop_pct=100.0,
                               days_persisted=0, affected_avg_cf_pct=0.0)
        assert r["classification"] == "site_outage"
        assert r["suppressed"] is False
        assert "immediate truck roll" in r["basis"]

    def test_majority_at_zero_cf_is_outage(self):
        r = classify_site_drop("S", TODAY, 3, 4, uniform_drop_pct=100.0,
                               affected_avg_cf_pct=0.0)
        assert r["classification"] == "site_outage"
        assert r["suppressed"] is False

    def test_exactly_half_is_not_a_majority(self):
        """2 of 4 dead is two inverter faults, not a dead site — stays with the
        ordinary single-inverter path (not suppressed either)."""
        r = classify_site_drop("S", TODAY, 2, 4, uniform_drop_pct=100.0,
                               affected_avg_cf_pct=0.0)
        assert r["classification"] != "site_outage"
        assert r["suppressed"] is False

    def test_dead_cf_threshold_is_honoured(self):
        """CF just above the configured dead threshold is a reduction, not death."""
        r = classify_site_drop("S", TODAY, 4, 4, uniform_drop_pct=-45.0,
                               affected_avg_cf_pct=0.6, dead_cf_pct_max=0.5)
        assert r["classification"] == "weather_transient"
        r = classify_site_drop("S", TODAY, 4, 4, uniform_drop_pct=-45.0,
                               affected_avg_cf_pct=0.5, dead_cf_pct_max=0.5)
        assert r["classification"] == "site_outage"

    def test_garbage_drop_pct_cannot_hide_a_dead_site(self):
        """Production logged uniform_drop_pct of -600% and -43% for a site at
        0 kWh (the trailing site average it divides by was collapsing too).
        The dead-site rule reads the inverters' own CF, so the drop% is moot."""
        for drop in (-600.0, -42.86, 100.0, 0.0):
            r = classify_site_drop("S", TODAY, 4, 4, uniform_drop_pct=drop,
                                   affected_avg_cf_pct=0.0)
            assert r["classification"] == "site_outage", drop

    def test_uniform_partial_drop_on_day_one_is_still_transient(self):
        """The suppression this filter exists for is untouched: a cloudy day
        takes every inverter down 45% to a CF of 12% and is suppressed."""
        r = classify_site_drop("S", TODAY, 4, 4, uniform_drop_pct=-45.0,
                               days_persisted=0, affected_avg_cf_pct=12.0)
        assert r["classification"] == "weather_transient"
        assert r["suppressed"] is True


# ── Rule 2: persistence backstop for partial uniform drops ──────────────────

class TestPersistentUniformDropIsOutage:
    def test_default_days_keeps_legacy_behaviour(self):
        """Existing callers pass neither new argument and get the old answer."""
        r = classify_site_drop("S", TODAY, 10, 10, -45.0)
        assert r["classification"] == "weather_transient"
        assert r["suppressed"] is True

    def test_drop_persisting_past_window_is_outage(self):
        r = classify_site_drop("S", TODAY, 4, 4, -45.0, days_persisted=3,
                               max_transient_days=3, affected_avg_cf_pct=12.0)
        assert r["classification"] == "site_outage"
        assert r["suppressed"] is False
        assert "3 days" in r["basis"]

    def test_drop_inside_window_still_suppressed(self):
        r = classify_site_drop("S", TODAY, 4, 4, -45.0, days_persisted=2,
                               max_transient_days=3, affected_avg_cf_pct=12.0)
        assert r["classification"] == "weather_transient"

    def test_persistent_curtailment_shape_is_also_outage(self):
        r = classify_site_drop("S", TODAY, 7, 10, -20.0, days_persisted=5,
                               affected_avg_cf_pct=15.0)
        assert r["classification"] == "site_outage"
        assert r["suppressed"] is False

    def test_single_inverter_never_becomes_site_outage(self):
        r = classify_site_drop("S", TODAY, 1, 10, -50.0, days_persisted=30,
                               affected_avg_cf_pct=0.0)
        assert r["classification"] == "genuine_fault"
        assert r["suppressed"] is False


# ── Functional: triage Check 5 against the production row shapes ────────────

def _load_triage():
    name = "om_triage_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _TRIAGE)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(REPO_ROOT))
    spec.loader.exec_module(mod)
    sys.modules[name] = mod
    return mod


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    """Answers the five SELECTs Check 5 issues and records every write."""

    def __init__(self, incidents, registry, cf_avg):
        self.incidents = incidents           # list[dict]  incident_tracker rows
        self.registry = registry             # list[dict]  inverter_registry rows
        self.cf_avg = cf_avg                 # cf_daily_summary 7-day avg
        self.writes: list[tuple[str, tuple]] = []
        self.committed = False

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("SELECT it.incident_id"):
            return _Cursor(self.incidents)
        if "FROM inverter_registry" in s and "COUNT(*)" in s:
            site = params[0]
            rows = [r for r in self.registry if r["ae_site_name"] == site]
            affected = sum(1 for r in rows
                           if r["last_cf_status"].lower() == "non-working")
            return _Cursor([{"total": len(rows), "affected": affected}])
        if "FROM cf_daily_summary" in s:
            return _Cursor([{"avg_cf": self.cf_avg}])
        if "FROM inverter_registry" in s and "last_cf_pct" in s:
            site = params[0]
            return _Cursor([{"last_cf_pct": r["last_cf_pct"]}
                            for r in self.registry
                            if r["ae_site_name"] == site
                            and r["last_cf_status"].lower() == "non-working"])
        if s.startswith("INSERT INTO alert_correlation_log") or s.startswith("UPDATE"):
            self.writes.append((s, tuple(params)))
            return _Cursor([])
        raise AssertionError(f"unexpected SQL: {s[:80]}")

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


SITE = "NVSD - Hartley Westbrook MS (Array West)"


def _westbrook(priority, age_days, notes=None, full_site_outage=0):
    # Anchor on the clock the code reads (datetime.now()), one hour past the
    # day boundary so `.days` is exactly `age_days`.
    detected = (datetime.now() - timedelta(days=age_days, hours=1)).isoformat()
    return [
        {"incident_id": 398 + i, "ae_site_name": SITE, "priority": priority,
         "fault_type": "362 - Inverter / irradiance check",
         "detected_at": detected, "notes": notes,
         "full_site_outage": full_site_outage}
        for i in range(4)
    ]


def _registry(cf, status):
    return [{"ae_site_name": SITE, "ae_inverter_name": f"INVERTER {i}.1",
             "last_cf_pct": cf, "last_cf_status": status} for i in range(1, 5)]


def _priority_updates(conn):
    return [w for w in conn.writes if w[0].startswith("UPDATE incident_tracker SET priority")]


class TestTriageCheck5:
    @pytest.fixture(autouse=True)
    def _mod(self):
        self.mod = _load_triage()
        self.config = {"thresholds": {"confirmation_days": 3,
                                      "non_working_cf_pct_max": 0.5}}

    def test_dead_site_day_one_is_raised_not_demoted(self, capsys):
        """The exact production shape on 2026-10-26: four HIGH_PRIORITY tickets,
        4/4 inverters at 0% CF, ticket age 0. The old code demoted all four."""
        conn = FakeConn(_westbrook("HIGH_PRIORITY", age_days=0),
                        _registry(0.0, "non-working"), cf_avg=25.9)
        self.mod.run_correlation_check(conn, self.config)
        ups = _priority_updates(conn)
        assert len(ups) == 4
        for sql, params in ups:
            assert "'HIGH_PRIORITY'" in sql and "full_site_outage = 1" in sql
            assert "'BATCH'" not in sql
        assert conn.committed
        out = capsys.readouterr().out
        assert "SITE OUTAGE" in out and "SUPPRESSED" not in out

    def test_demoted_tickets_are_restored(self):
        """Tickets the old code already parked at BATCH come back."""
        conn = FakeConn(_westbrook("BATCH", age_days=14,
                                  notes="A3 correlation: ... downgraded"),
                        _registry(0.0, "non-working"), cf_avg=25.9)
        self.mod.run_correlation_check(conn, self.config)
        ups = _priority_updates(conn)
        assert len(ups) == 4 and all("'HIGH_PRIORITY'" in u[0] for u in ups)

    def test_already_high_priority_site_outage_is_idempotent(self):
        """Second run on a correctly-flagged ticket writes no priority update
        and appends no second note."""
        conn = FakeConn(_westbrook("HIGH_PRIORITY", age_days=1, full_site_outage=1,
                                  notes="x | A3 correlation: SITE OUTAGE: ..."),
                        _registry(0.0, "non-working"), cf_avg=25.9)
        self.mod.run_correlation_check(conn, self.config)
        assert _priority_updates(conn) == []
        assert not [w for w in conn.writes if "SET notes" in w[0]]

    def test_cloudy_day_is_still_suppressed_once(self):
        """A real transient — every inverter at 12% CF, day 1 — is demoted, and
        the note is appended only when it is not already present."""
        # Yesterday's note carried a different drop% — the dedup must key on
        # the stable marker, not the full text, or the ticket collects one
        # note per day as Westbrook did (13 of them).
        basis_note = ("A3 correlation: 100% of 4 inverters dropped 91% uniformly "
                      "— likely weather/grid transient — downgraded from "
                      "HIGH_PRIORITY to BATCH")
        conn = FakeConn(_westbrook("HIGH_PRIORITY", age_days=0, notes=basis_note),
                        _registry(12.0, "non-working"), cf_avg=25.9)
        self.mod.run_correlation_check(conn, self.config)
        ups = _priority_updates(conn)
        assert len(ups) == 4 and all("'BATCH'" in u[0] for u in ups)
        assert not [w for w in conn.writes if "SET notes" in w[0]], \
            "identical note must not be appended a second time"

    def test_cloudy_drop_persisting_past_window_is_raised(self):
        conn = FakeConn(_westbrook("BATCH", age_days=3),
                        _registry(12.0, "non-working"), cf_avg=25.9)
        self.mod.run_correlation_check(conn, self.config)
        ups = _priority_updates(conn)
        assert len(ups) == 4 and all("'HIGH_PRIORITY'" in u[0] for u in ups)

    def test_main_passes_config_to_check_5(self):
        """The thresholds come from om-config; a call that drops `config` would
        silently fall back to the defaults."""
        src = _TRIAGE.read_text()
        assert "run_correlation_check(conn, config, dry_run=args.dry_run)" in src
