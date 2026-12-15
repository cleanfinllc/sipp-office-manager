"""storage_monitor: unknown is not zero, and an alert is raised once.

Pins WS7 items 3-4. The provider row shapes are what Tesla's get_bess_data
really returns (core/providers/monitoring/tesla.py): daily totals, soc/temp
None.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from core.run_health import RunHealth
from core.script_loader import load_script

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "storage-monitor" / "scripts" / "run_storage_monitor.py"
DAY = date(2026, 11, 9)


@pytest.fixture()
def sm():
    return load_script(SCRIPT, "_run_storage_monitor_t")


class _Cur:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, log, open_alert=False):
        self.log, self.open_alert = log, open_alert

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.log.append((sql, params))
        if "FROM storage_registry WHERE project_co" in sql:
            return _Cur([{"storage_id": 5}])
        if "FROM bess_daily_summary WHERE storage_id" in sql:
            return _Cur()
        if "FROM incident_tracker" in sql and sql.startswith("SELECT"):
            return _Cur([{"?column?": 1}] if self.open_alert else [])
        return _Cur()


def _wire(sm, monkeypatch, log, fetch, open_alert=False):
    monkeypatch.setattr(sm, "get_connection", lambda name: FakeConn(log, open_alert))
    import core.config_loader as cl
    import json
    import tempfile
    f = Path(tempfile.mkdtemp()) / "bess.json"
    f.write_text(json.dumps({"assets": [{"project_co": "Entity1 LLC", "oem": "Tesla"}]}))
    monkeypatch.setattr(cl, "config_path", lambda name: f)
    monkeypatch.setattr(sm, "_fetch_live_telemetry", fetch)


def _inserts(log):
    return [p for s, p in log if s.startswith("INSERT INTO bess_daily_summary")]


def test_failed_fetch_writes_no_row_and_exits_2(sm, monkeypatch):
    log = []
    health = RunHealth("t")

    def fetch(storage_id, llc, d, oem="", health=None):
        health.fail(f"{llc}: telemetry fetch raised RuntimeError: 401")
        return None

    _wire(sm, monkeypatch, log, fetch)
    sm.pull_telemetry(DAY, health=health)
    assert _inserts(log) == []
    assert health.exit_code() == 2


def test_unbound_asset_writes_no_row_but_is_not_degraded(sm, monkeypatch):
    log = []
    health = RunHealth("t")
    _wire(sm, monkeypatch, log, lambda *a, **k: None)
    sm.pull_telemetry(DAY, health=health)
    assert _inserts(log) == []
    assert health.exit_code() == 0


def test_good_fetch_inserts_with_null_for_unmeasured(sm, monkeypatch):
    log = []
    health = RunHealth("t")
    row = {"charge_kwh": 120.5, "discharge_kwh": 100.0, "soc_avg_pct": None,
           "max_temp_c": None, "throughput_mwh": 0.2205, "rte_pct": 83.0}
    _wire(sm, monkeypatch, log, lambda *a, **k: row)
    sm.pull_telemetry(DAY, health=health)
    (params,) = _inserts(log)
    assert params[2] == 120.5 and params[3] == 100.0
    assert params[5] is None  # soh_pct unmeasured stays NULL
    assert health.exit_code() == 0


class _Provider:
    capabilities = None

    def __init__(self, rows=None, exc=None):
        self.rows, self.exc = rows, exc

    def get_bess_data(self, site, start, end):
        if self.exc:
            raise self.exc
        return self.rows


def _live(sm, monkeypatch, provider):
    import core.providers.monitoring.factory as fac
    from core.providers.monitoring.capabilities import Capability
    provider.capabilities = {Capability.BESS}
    monkeypatch.setattr(fac, "get_monitoring_provider", lambda provider_name=None: provider)
    monkeypatch.setattr(sm, "_binding_site_ref", lambda llc, oem: "SITE-1")


def test_provider_exception_returns_none_and_degrades(sm, monkeypatch):
    _live(sm, monkeypatch, _Provider(exc=RuntimeError("HTTP 401")))
    health = RunHealth("t")
    assert sm._fetch_live_telemetry(5, "Entity1 LLC", DAY, oem="Tesla", health=health) is None
    assert health.exit_code() == 2


def test_empty_bound_fetch_returns_none_and_degrades(sm, monkeypatch):
    _live(sm, monkeypatch, _Provider(rows=[]))
    health = RunHealth("t")
    assert sm._fetch_live_telemetry(5, "Entity1 LLC", DAY, oem="Tesla", health=health) is None
    assert health.exit_code() == 2


def test_real_tesla_row_is_returned_with_unmeasured_fields_null(sm, monkeypatch):
    row = {"timestamp": "2026-11-09", "soc_pct": None, "power_kw": None,
           "energy_charged_kwh": 88.2, "energy_discharged_kwh": 70.1, "solar_kwh": 300.0,
           "temperature_c": None, "status": "ok"}
    _live(sm, monkeypatch, _Provider(rows=[row]))
    t = sm._fetch_live_telemetry(5, "Entity1 LLC", DAY, oem="Tesla", health=RunHealth("t"))
    assert t["charge_kwh"] == 88.2 and t["soh_pct"] is None and t["availability_pct"] is None


def test_all_none_energy_row_is_not_a_zero_day(sm, monkeypatch):
    row = {"timestamp": "2026-11-09", "energy_charged_kwh": None, "energy_discharged_kwh": None}
    _live(sm, monkeypatch, _Provider(rows=[row]))
    health = RunHealth("t")
    assert sm._fetch_live_telemetry(5, "E", DAY, oem="Tesla", health=health) is None
    assert health.exit_code() == 2


ALERT = {"storage_id": 5, "project_co": "Entity1 LLC", "alert_type": "thermal",
         "message": "Entity1 LLC (Tesla): Max temp 47.0°C exceeds 45°C limit", "severity": "medium"}


def test_alert_not_reinserted_while_one_is_open(sm, monkeypatch):
    log = []
    monkeypatch.setattr(sm, "get_connection", lambda name: FakeConn(log, open_alert=True))
    assert sm.insert_alert_once(ALERT) is False
    assert not [s for s, _ in log if s.startswith("INSERT INTO incident_tracker")]


def test_new_alert_inserts_with_explicit_origin(sm, monkeypatch):
    log = []
    monkeypatch.setattr(sm, "get_connection", lambda name: FakeConn(log, open_alert=False))
    assert sm.insert_alert_once(ALERT) is True
    sql, params = [(s, p) for s, p in log if s.startswith("INSERT INTO incident_tracker")][0]
    assert "origin" in sql
    assert sm.STORAGE_ORIGIN in params
    assert params[3].startswith("[thermal] ")
