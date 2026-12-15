"""WS10 items 7-11, 13, 14 -- providers, curtailment, REC tracker, BESS, market feed."""
from __future__ import annotations

import csv
import importlib.util
import io
import json
import sys
import time
import urllib.error
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── item 7: Tesla get_energy_production against the REAL response shape ─────

# The documented live shape (tesla.py get_bess_data, verified 2026-06-12): a
# DICT whose time_series holds 5-minute Wh buckets, local-offset timestamps.
TESLA_CALENDAR_HISTORY = {
    "response": {
        "serial_number": "STE00000000-00000",
        "installation_time_zone": "America/Los_Angeles",
        "time_series": [
            {"timestamp": "2026-06-10T00:00:00-07:00", "solar_energy_exported": 0.0,
             "battery_energy_exported": 0.0, "battery_energy_imported_from_grid": 100.0,
             "battery_energy_imported_from_solar": 0.0,
             "battery_energy_imported_from_generator": 0.0},
            {"timestamp": "2026-06-10T12:00:00-07:00", "solar_energy_exported": 1500.0,
             "battery_energy_exported": 0.0, "battery_energy_imported_from_grid": 0.0,
             "battery_energy_imported_from_solar": 300.0,
             "battery_energy_imported_from_generator": 0.0},
            {"timestamp": "2026-06-10T12:05:00-07:00", "solar_energy_exported": 1750.5,
             "battery_energy_exported": 50.0, "battery_energy_imported_from_grid": 0.0,
             "battery_energy_imported_from_solar": 0.0,
             "battery_energy_imported_from_generator": 0.0},
            {"timestamp": "2026-06-11T12:00:00-07:00", "solar_energy_exported": 2000.0},
        ],
    }
}


def _tesla(monkeypatch, response):
    from core.providers.monitoring import tesla
    p = tesla.TeslaProvider(access_token="tok", refresh_token="rt", client_id="c",
                            client_secret="s", site_id="123")
    p._token_expiry = time.time() + 3600
    monkeypatch.setattr(p, "_api", lambda path, strict=False: response)
    return p


def test_tesla_energy_production_parses_the_dict_time_series(monkeypatch):
    p = _tesla(monkeypatch, TESLA_CALENDAR_HISTORY)
    out = p.get_energy_production("123", date(2026, 6, 10), date(2026, 6, 11))
    assert [(r["timestamp"], r["energy_kwh"]) for r in out] == [
        ("2026-06-10", 3.251), ("2026-06-11", 2.0)]


def test_tesla_energy_and_bess_share_one_parser(monkeypatch):
    """Same day, same series: the solar kWh of the two methods must agree."""
    p = _tesla(monkeypatch, TESLA_CALENDAR_HISTORY)
    energy = {r["timestamp"]: r["energy_kwh"] for r in
              p.get_energy_production("123", date(2026, 6, 10), date(2026, 6, 11))}
    bess = {r["timestamp"]: r["solar_kwh"] for r in p.get_bess_data(
        "123", datetime(2026, 6, 10), datetime(2026, 6, 11))}
    assert energy == bess


def test_tesla_day_with_no_solar_values_is_absent_not_zero(monkeypatch):
    resp = {"response": {"time_series": [
        {"timestamp": "2026-06-12T00:00:00-07:00", "battery_energy_exported": 5.0}]}}
    p = _tesla(monkeypatch, resp)
    assert p.get_energy_production("123", date(2026, 6, 12), date(2026, 6, 12)) == []


# ── item 8: expired token raises, it does not read as "no energy" ───────────

def _http_error(code):
    return urllib.error.HTTPError("http://x", code, "err", {}, None)


def test_tesla_401_raises_auth_error_in_strict_mode(monkeypatch):
    from core.providers.monitoring import tesla
    from core.providers.monitoring.errors import ProviderAuthError, ProviderUnavailable
    p = tesla.TeslaProvider(access_token="tok", refresh_token="rt", client_id="c",
                            client_secret="s", site_id="123")
    p._token_expiry = time.time() + 3600

    def boom(req, timeout=0):
        raise _http_error(401)

    monkeypatch.setattr(tesla, "urlopen", boom)
    with pytest.raises(ProviderAuthError):
        p.get_energy_production("123", date(2026, 6, 10), date(2026, 6, 10))
    # the non-strict surface other callers use is unchanged
    assert p._api("/api/1/products") is None

    monkeypatch.setattr(tesla, "urlopen", lambda req, timeout=0: (_ for _ in ()).throw(_http_error(503)))
    with pytest.raises(ProviderUnavailable):
        p.get_energy_production("123", date(2026, 6, 10), date(2026, 6, 10))


def test_enphase_401_after_refresh_raises_auth_error(monkeypatch):
    from core.providers.monitoring import enphase
    from core.providers.monitoring.errors import ProviderAuthError
    p = enphase.EnphaseAdapter(api_key="k", client_id="c", client_secret="s",
                               refresh_token="rt", system_id="9")
    p._access_token, p._token_expiry = "tok", time.time() + 3600

    def boom(req, timeout=0):
        raise _http_error(401)

    monkeypatch.setattr(enphase, "urlopen", boom)
    with pytest.raises(ProviderAuthError):
        p.get_energy_production("9", date(2026, 6, 10), date(2026, 6, 10))


def test_enphase_valid_response_still_parses(monkeypatch):
    from core.providers.monitoring import enphase
    p = enphase.EnphaseAdapter(api_key="k", client_id="c", client_secret="s",
                               refresh_token="rt", system_id="9")
    monkeypatch.setattr(p, "_api_get", lambda path, strict=False: {
        "system_id": 9, "start_date": "2026-06-09", "production": [41000, 52000, 0]})
    out = p.get_energy_production("9", date(2026, 6, 10), date(2026, 6, 10))
    assert [(r["timestamp"], r["energy_kwh"]) for r in out] == [("2026-06-10", 52.0)]


# ── items 9 + 10: curtailment ───────────────────────────────────────────────

@pytest.fixture(scope="module")
def ct():
    return _load("ct_ws10", "modules/curtailment-tracker/scripts/run_curtailment_tracker.py")


@pytest.mark.parametrize("gap,expected,ok", [
    (-5.0, 100.0, False),        # 5 %, 5 kWh: ordinary weather noise
    (-40.0, 100.0, False),       # 40 % but only 40 kWh: below the kWh floor
    (-60.0, 1000.0, False),      # 60 kWh but 6 %: below the pct floor
    (-200.0, 1000.0, True),      # 20 %, 200 kWh
    (-50.0, 333.0, True),        # exactly at both floors (15.02 %, 50 kWh)
    (None, 1000.0, False),       # NULL gap is unknown, never an event
    (-200.0, None, False),
    (-200.0, 0, False),
    (30.0, 1000.0, False),       # positive gap
])
def test_deadband(ct, gap, expected, ok):
    assert ct.passes_deadband(gap, expected, 15.0, 50.0) is ok


def test_deadband_defaults_and_config_override(ct, monkeypatch):
    import core.config_loader as cl
    monkeypatch.setattr(cl, "get_config", lambda name: {})
    assert ct.load_deadband() == (15.0, 50.0)
    monkeypatch.setattr(cl, "get_config",
                        lambda name: {"curtailment": {"min_gap_pct": 25, "min_gap_kwh": 80}})
    assert ct.load_deadband() == (25.0, 80.0)


def test_stale_events_are_the_ones_without_a_current_candidate(ct):
    existing = [{"event_id": 1, "site_id": 5, "d": date(2026, 11, 1)},
                {"event_id": 2, "site_id": 5, "d": date(2026, 11, 2)}]
    assert ct.stale_event_ids(existing, {(5, "2026-11-01")}) == [2]
    assert ct.stale_event_ids(existing, set()) == [1, 2]


class _Cur:
    def __init__(self, rows=None, one=None):
        self._rows, self._one = rows or [], one

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one


PARAMS: list = []


class _CtConn:
    """Scripted om connection for run_curtailment_tracker.main()."""

    def __init__(self, log, kpi_rows, existing):
        self.log, self.kpi_rows, self.existing = log, kpi_rows, existing

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.log.append(sql)
        PARAMS.append(params)
        if "FROM site_registry" in sql:
            return _Cur([{"site_id": 5, "project_co": "Alpha LLC"}])
        if "FROM performance_kpi_daily" in sql:
            return _Cur(self.kpi_rows)
        if "INSERT INTO curtailment_events" in sql:
            return _Cur(one={"inserted": False})          # row already existed
        if "FROM curtailment_events" in sql:
            return _Cur(self.existing)
        return _Cur()


def test_rerun_refreshes_existing_events_and_retracts_cleared_ones(ct, monkeypatch, capsys):
    log: list = []
    PARAMS.clear()
    kpi_rows = [{"site_id": 5, "report_date": date(2026, 11, 3), "actual_kwh": 600.0,
                 "expected_kwh": 1000.0, "yield_gap_kwh": -400.0, "yield_gap_usd": -48.0}]
    existing = [{"event_id": 10, "site_id": 5, "d": date(2026, 11, 3)},
                {"event_id": 11, "site_id": 5, "d": date(2026, 11, 2)}]   # gap since cleared
    monkeypatch.setattr(ct, "get_connection", lambda *_a, **_k: _CtConn(log, kpi_rows, existing))
    monkeypatch.setattr(ct, "compute_deemed_revenue", lambda llc, kwh: kwh * 0.1)
    monkeypatch.setattr(ct, "load_deadband", lambda: (15.0, 50.0))
    monkeypatch.setattr(sys, "argv", ["run_curtailment_tracker.py", "--month", "2026-11"])
    ct.main()
    insert = next(s for s in log if "INSERT INTO curtailment_events" in s)
    assert "DO UPDATE SET" in insert and "DO NOTHING" not in insert
    # Retraction is SOFT: the row is kept, marked and zeroed. A hard DELETE
    # here would let a changed deadband erase recorded events for good.
    assert not [s for s in log if "DELETE" in s.upper()]
    retracts = [(s, p) for s, p in zip(log, PARAMS)
                if s.strip().startswith("UPDATE curtailment_events")]
    assert len(retracts) == 1
    sql, params = retracts[0]
    assert "lost_kwh = 0" in sql and "deemed_revenue_usd = 0" in sql
    assert params == ("retracted", 11)
    assert "cause = EXCLUDED.cause" in insert, "a gap that returns must un-retract the row"
    out = capsys.readouterr().out
    assert "1 refreshed" in out and "1 retracted" in out
    assert "billing_adjustments" not in "".join(log), "the tracker is record-only"


def test_an_already_retracted_event_is_not_retracted_again(ct):
    existing = [{"event_id": 1, "site_id": 5, "d": date(2026, 11, 1), "cause": "retracted"},
                {"event_id": 2, "site_id": 5, "d": date(2026, 11, 2),
                 "cause": "yield_gap_detection"}]
    assert ct.stale_event_ids(existing, set()) == [2]


def test_tracker_source_never_deletes_an_event():
    src = (Path(__file__).resolve().parents[2] / "modules" / "curtailment-tracker"
           / "scripts" / "run_curtailment_tracker.py").read_text()
    assert "DELETE FROM curtailment_events" not in src


def test_detect_applies_the_deadband(ct, monkeypatch):
    rows = [
        {"site_id": 5, "report_date": date(2026, 11, 1), "actual_kwh": 95.0,
         "expected_kwh": 100.0, "yield_gap_kwh": -5.0, "yield_gap_usd": -1.0},
        {"site_id": 5, "report_date": date(2026, 11, 2), "actual_kwh": 700.0,
         "expected_kwh": 1000.0, "yield_gap_kwh": -300.0, "yield_gap_usd": -36.0},
    ]
    monkeypatch.setattr(ct, "get_connection", lambda *_a, **_k: _CtConn([], rows, []))
    monkeypatch.setattr(ct, "load_deadband", lambda: (15.0, 50.0))
    ev = ct.detect_curtailment(5, month="2026-11")
    assert [e["report_date"] for e in ev] == ["2026-11-02"]


# ── item 11: rec_tracker targets the unique index ───────────────────────────

def test_rec_tracker_upsert_names_its_conflict_target(monkeypatch):
    rt = _load("rt_ws10", "modules/rec-tracker/scripts/run_rec_tracker.py")
    stmts: list = []

    class _C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=()):
            stmts.append(sql)

    monkeypatch.setattr(rt, "get_connection", lambda *_a, **_k: _C())
    monkeypatch.setattr(rt, "_load_incentives", lambda: [{
        "project_co": "Alpha LLC", "asset_basis": 100000, "annual_mwh": 500,
        "rec_price_per_mwh": 2.0, "rec_type": "rec", "registry": "WREGIS"}])
    monkeypatch.setattr(sys, "argv", ["run_rec_tracker.py", "--year", "2026"])
    rt.main()
    env = next(s for s in stmts if "INSERT INTO environmental_assets" in s)
    assert "ON CONFLICT (project_co, asset_type, vintage_year)" in env
    assert "status = 'pending'" in env, "a certified/sold row must not be rewritten"


# ── item 13: bess_sizing ────────────────────────────────────────────────────

def test_annual_kwh_bounds_throughput():
    from core.bess_calculator import sweep_bess_scenarios
    tariff = {"avg_spread_usd_kwh": 0.10}
    free = sweep_bess_scenarios(100, 10_000_000, tariff=tariff)
    capped = sweep_bess_scenarios(100, 20_000, tariff=tariff)
    biggest = max(s["usable_kwh"] for s in free)
    assert biggest * 365 > 20_000, "fixture: the cap must actually bind"
    for s in capped:
        assert s["annual_revenue_usd"] <= 20_000 * 0.10 + 1
    assert sum(s["annual_revenue_usd"] for s in capped) < sum(s["annual_revenue_usd"] for s in free)


def test_no_revenue_gives_null_payback_and_valid_json():
    from core.bess_calculator import sweep_bess_scenarios
    scenarios = sweep_bess_scenarios(100, 350_000, tariff={"avg_spread_usd_kwh": 0.0})
    assert scenarios
    for s in scenarios:
        assert s["payback_years"] is None
    json.dumps(scenarios, allow_nan=False)      # Infinity would raise ValueError


def test_non_positive_consumption_yields_no_scenario():
    from core.bess_calculator import size_bess, sweep_bess_scenarios
    assert sweep_bess_scenarios(100, 0) == []
    assert "error" in size_bess(100, 0)


# ── item 14: market_feed winter window ──────────────────────────────────────

@pytest.fixture(scope="module")
def mf():
    return _load("mf_ws10", "modules/market-feed/scripts/run_market_feed.py")


def test_window_boundaries_are_pacific_midnight(mf):
    assert mf.pacific_midnight_gmt(date(2026, 7, 15)) == "20260715T07:00-0000"   # PDT
    assert mf.pacific_midnight_gmt(date(2026, 12, 15)) == "20261215T08:00-0000"  # PST


def test_expected_hours_follow_dst(mf):
    assert mf.expected_hours(date(2026, 3, 8)) == 23     # spring forward
    assert mf.expected_hours(date(2026, 11, 1)) == 25    # fall back
    assert mf.expected_hours(date(2026, 12, 15)) == 24


def _fake_oasis(mf, start_param, end_param, node):
    """A PRC_LMP CSV honouring OASIS semantics: rows whose INTERVAL START (GMT)
    lies in [startdatetime, enddatetime); OPR_DT/OPR_HR are Pacific operating
    day / hour-ending."""
    fmt = "%Y%m%dT%H:%M-0000"
    lo = datetime.strptime(start_param, fmt).replace(tzinfo=timezone.utc)
    hi = datetime.strptime(end_param, fmt).replace(tzinfo=timezone.utc)
    rows = []
    day = date(2026, 10, 25)
    while day <= date(2026, 12, 31):
        local_midnight = datetime(day.year, day.month, day.day, tzinfo=mf.PACIFIC)
        for h in range(1, mf.expected_hours(day) + 1):
            t = (local_midnight.astimezone(timezone.utc) + timedelta(hours=h - 1))
            if lo <= t < hi:
                rows.append({"OPR_DT": day.isoformat(), "OPR_HR": h, "LMP_TYPE": "LMP",
                             "MW": 30.0 + h})
        day += timedelta(days=1)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=["OPR_DT", "OPR_HR", "LMP_TYPE", "MW"])
    w.writeheader()
    w.writerows(rows)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("prices.csv", buf.getvalue())
    return zbuf.getvalue()


def test_winter_last_day_is_complete_with_pacific_window_and_kept(mf, monkeypatch):
    monkeypatch.setattr(mf, "_fetch_zip",
                        lambda p: _fake_oasis(mf, p["startdatetime"], p["enddatetime"], p["node"]))
    begin, end = date(2026, 12, 1), date(2026, 12, 8)
    hourly = mf.fetch_dam_hourly("N", begin, end)
    days = {d: mf.aggregate_day(h) for d, h in hourly.items()}
    assert days["2026-12-07"]["hours_counted"] == 24, \
        "the final operating day must carry its 24th hour"
    kept = mf.complete_days(days, begin, end)
    assert sorted(kept) == [f"2026-12-0{i}" for i in range(1, 8)]


def test_the_old_fixed_0700_window_leaves_the_last_winter_day_at_23_hours(mf, monkeypatch):
    """The defect, reproduced: T07:00Z is 23:00 PST, so HE24 of the final day
    (07:00-08:00Z the next morning) falls outside [start, end)."""
    old = lambda p: _fake_oasis(  # noqa: E731
        mf, "20261201T07:00-0000", "20261208T07:00-0000", p["node"])
    monkeypatch.setattr(mf, "_fetch_zip", old)
    hourly = mf.fetch_dam_hourly("N", date(2026, 12, 1), date(2026, 12, 8))
    assert len(hourly["2026-12-07"]) == 23
    # ... and a flat ">= 23" filter would have stored it as a complete day:
    agg = mf.aggregate_day(hourly["2026-12-07"])
    assert agg["hours_counted"] >= 23
    assert mf.complete_days({"2026-12-07": agg}, date(2026, 12, 1), date(2026, 12, 8)) == {}


def test_spring_forward_day_with_23_hours_is_complete(mf):
    agg = {"hours_counted": 23}
    assert mf.complete_days({"2026-03-08": agg}, date(2026, 3, 1), date(2026, 3, 31))
    assert not mf.complete_days({"2026-03-09": agg}, date(2026, 3, 1), date(2026, 3, 31))
