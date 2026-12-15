"""WS10 items 1, 3, 5, 12, 13 -- meter true-up and the AlsoEnergy client."""
from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pytest
from tests.support.aio import run_coro

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "meter-trueup" / "scripts"


def _load(name, fname):
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / fname)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── item 1: an AlsoEnergy HTTP failure must RAISE ───────────────────────────

class _Resp:
    def __init__(self, status, payload=None, text="denied"):
        self.status, self._payload, self._text = status, payload, text

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    def __init__(self, status, payload=None):
        self._r = _Resp(status, payload)

    def get(self, url, params=None, headers=None):
        return self._r

    def post(self, url, params=None, json=None, headers=None):
        return self._r


def test_hardware_401_raises_auth_error_not_empty_list():
    from core.providers.monitoring import alsoenergy_client as c
    from core.providers.monitoring.errors import ProviderAuthError
    with pytest.raises(ProviderAuthError):
        run_coro(c.fetch_site_hardware(_Session(401), "tok", 999))


@pytest.mark.parametrize("status", [429, 500, 503])
def test_hardware_5xx_and_429_raise_unavailable(status):
    from core.providers.monitoring import alsoenergy_client as c
    from core.providers.monitoring.errors import ProviderUnavailable
    with pytest.raises(ProviderUnavailable):
        run_coro(c.fetch_site_hardware(_Session(status), "tok", 999))


def test_hardware_200_still_returns_the_payload():
    from core.providers.monitoring import alsoenergy_client as c
    sid, raw = run_coro(c.fetch_site_hardware(_Session(200, [{"id": 1}]), "tok", 999))
    assert (sid, raw) == (999, [{"id": 1}])


def test_meter_month_non_200_raises_instead_of_none():
    from core.providers.monitoring import alsoenergy_client as c
    from core.providers.monitoring.errors import ProviderAuthError
    meters = [{"hardwareId": 202, "energyField": "KWHnet", "name": "POI#1"}]
    with pytest.raises(ProviderAuthError):
        run_coro(c.query_meter_month(_Session(401), "tok", 999, meters, 2026, 5))


def test_meter_month_negative_diff_is_unknown_not_a_reading():
    """A register reset / meter swap makes the BinMonth Diff negative."""
    from core.providers.monitoring import alsoenergy_client as c
    meters = [{"hardwareId": 202, "energyField": "KWHnet", "name": "POI#1"}]
    payload = {"items": [{"timestamp": "2026-05-01T00:00:00-07:00", "data": [-123456.0]}]}
    out = run_coro(c.query_meter_month(_Session(200, payload), "tok", 999, meters, 2026, 5))
    assert out == {202: None}


def test_driver_meter_fetch_propagates_the_failure(monkeypatch):
    """AlsoEnergyDriver.get_meter_energy is what fetch_and_trueup calls; the
    401 must reach its ``except Exception`` so LAST_RUN_STATS counts it."""
    from core.providers.monitoring.alsoenergy import AlsoEnergyDriver
    from core.providers.monitoring.errors import ProviderAuthError
    drv = AlsoEnergyDriver.__new__(AlsoEnergyDriver)
    monkeypatch.setattr(drv, "_session", lambda: _Session(401), raising=False)
    monkeypatch.setattr(drv, "_token", lambda: "tok", raising=False)
    with pytest.raises(ProviderAuthError):
        drv.get_meter_energy("999", 2026, 5)


# ── item 3: partial logger month ────────────────────────────────────────────

def test_period_ready_waits_for_the_last_days_kpi_row():
    from core.finance.period import period_ready
    assert not period_ready(2026, 10, today=date(2026, 10, 31))      # month not over
    assert not period_ready(2026, 10, today=date(2026, 11, 1))       # KPI job runs 07:20
    assert period_ready(2026, 10, today=date(2026, 11, 2))
    assert period_ready(2025, 12, today=date(2026, 1, 2))            # year wrap
    assert not period_ready(2025, 12, today=date(2026, 1, 1))


def test_logger_month_missing_a_day_has_null_variance():
    rmt = _load("rmt_ws10", "run_meter_trueup.py")
    # 30 of 31 days: the old code compared this with a full meter month.
    assert rmt.compute_variance(10_000.0, 9_700.0, 30, 31) == (None, None)
    assert rmt.compute_variance(10_000.0, 9_700.0, 31, 31) == (300.0, 3.09)


def test_logger_with_no_data_is_null_not_zero_percent():
    rmt = _load("rmt_ws10b", "run_meter_trueup.py")
    assert rmt.compute_variance(5_000.0, 0.0, 0, 31) == (None, None), \
        "variance 0 reads as 'meter and logger agree perfectly'"


class _RecConn:
    """get_connection stand-in: answers by SQL text, records writes."""

    def __init__(self, writes):
        self.writes = writes
        self._sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self._sql = sql
        if "INSERT INTO meter_trueup" in sql:
            self.writes.append(params)
        return self

    def fetchone(self):
        return {"project_co": "Alpha LLC"}

    def fetchall(self):
        return []


def test_run_trueup_writes_null_variance_and_logger_days(monkeypatch):
    rmt = _load("rmt_ws10c", "run_meter_trueup.py")
    writes: list = []
    monkeypatch.setattr(rmt, "get_connection", lambda *_a, **_k: _RecConn(writes))
    out = rmt.run_trueup(site_id=1, period_year=2026, period_month=10,
                         logger_kwh=9_700.0, meter_kwh=10_000.0,
                         logger_days=30, days_in_month=31)
    (row,) = out
    assert row["variance_pct"] is None and row["variance_kwh"] is None
    assert row["logger_days"] == 30
    (params,) = writes
    assert params[-1] == 30 and params[-2] is None and params[-3] is None


# ── items 5 + 13: partial / implausible meter fetch is not stored ────────────

class _FetchConn(_RecConn):
    def fetchall(self):
        s = self._sql
        if "SUM(ir.rated_kw)" in s:
            return [{"site_id": 1, "project_co": "Alpha LLC", "capacity_kw": 100.0}]
        if "ae_site_name, site_id" in s:
            return [{"ae_site_name": "AE Alpha", "site_id": 1}]
        return []

    def fetchone(self):
        return {"total": 100_000.0, "n_days": 31}


class _Binding:
    provider = "alsoenergy"

    def __init__(self, ext, name):
        self.external_site_id, self.site_name = ext, name


class _Driver:
    def __init__(self, per_site):
        self.per_site = per_site

    def get_meter_energy(self, ext, year, month):
        r = self.per_site[ext]
        if isinstance(r, Exception):
            raise r
        return r

    def close(self):
        pass


def _run_fetch(monkeypatch, driver, bindings):
    fmr = _load("fmr_ws10", "fetch_meter_readings.py")
    written: list = []
    monkeypatch.setattr(fmr, "_can_reach_ae", lambda: True)
    monkeypatch.setattr(fmr, "_get_driver", lambda: driver)
    monkeypatch.setattr(fmr, "_ae_bindings", lambda llc: bindings)
    monkeypatch.setattr(fmr, "get_connection", lambda *_a, **_k: _FetchConn(written))

    import run_meter_trueup
    monkeypatch.setattr(run_meter_trueup, "run_trueup",
                        lambda **kw: written.append(kw) or [])
    results = fmr.fetch_and_trueup(2026, 7, dry_run=True)
    return fmr, written, results


def test_partial_meter_fetch_is_skipped_and_named(monkeypatch, capsys):
    from core.providers.monitoring.errors import ProviderAuthError
    driver = _Driver({
        "1": [{"meter_name": "POI#1", "kwh": 40_000.0}],
        "2": ProviderAuthError("401"),         # second AE site of the same entity
    })
    fmr, written, _ = _run_fetch(
        monkeypatch, driver, [_Binding("1", "AE Alpha N"), _Binding("2", "AE Alpha S")])
    out = capsys.readouterr().out
    assert written == [], "40,000 kWh is only the first site's half of the month"
    assert "INCOMPLETE" in out and "AE Alpha S" in out
    assert fmr.SKIPPED_INCOMPLETE == ["Alpha LLC"]
    assert fmr.LAST_RUN_STATS["failed"] == 1


def test_meter_with_no_kwh_makes_the_entity_incomplete(monkeypatch, capsys):
    driver = _Driver({"1": [{"meter_name": "POI#1", "kwh": 40_000.0},
                            {"meter_name": "POI#2", "kwh": None}]})
    fmr, written, _ = _run_fetch(monkeypatch, driver, [_Binding("1", "AE Alpha")])
    assert written == [] and fmr.SKIPPED_INCOMPLETE == ["Alpha LLC"]
    assert "POI#2" in capsys.readouterr().out


def test_implausible_meter_kwh_is_not_written(monkeypatch, capsys):
    # 100 kW x 24 h x 31 d = 74,400 kWh is the physical ceiling.
    driver = _Driver({"1": [{"meter_name": "POI#1", "kwh": 9_999_999.0}]})
    fmr, written, _ = _run_fetch(monkeypatch, driver, [_Binding("1", "AE Alpha")])
    assert written == []
    assert "physical maximum" in capsys.readouterr().out


def test_a_complete_plausible_month_still_writes(monkeypatch):
    driver = _Driver({"1": [{"meter_name": "POI#1", "kwh": 40_000.0}]})
    _fmr, written, _ = _run_fetch(monkeypatch, driver, [_Binding("1", "AE Alpha")])
    (kw,) = written
    assert kw["meter_kwh"] == 40_000.0 and kw["logger_days"] == 31


def test_max_plausible_meter_kwh():
    fmr = _load("fmr_ws10b", "fetch_meter_readings.py")
    assert fmr.max_plausible_meter_kwh(100.0, 31) == pytest.approx(74_400.0)
    assert fmr.max_plausible_meter_kwh(None, 31) is None
    assert fmr.max_plausible_meter_kwh(0, 31) is None
