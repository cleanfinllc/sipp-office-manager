"""WS10 items 2, 4, 6 -- the KPI job: unknown is not zero.

Every fixture here is shaped like what the database and the providers return
(RealDict rows, the documented provider payloads), not what the code under test
would like to receive.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KPI = ROOT / "scripts" / "populate_performance_kpi.py"


def _load_kpi():
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("kpi_ws10", KPI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


kpi = _load_kpi()


# ── item 4: actual_kwh mixes unknown and zero ───────────────────────────────

REGISTRY = [
    {"inverter_id": 1, "name": "Alpha Array", "rated_kw": 100.0},
    {"inverter_id": 2, "name": "Alpha Array", "rated_kw": 100.0},
]


def test_silent_inverter_is_not_credited_the_site_average():
    """Inverter 2 returned nothing. The old formula multiplied the REPORTING
    mean by the whole registry capacity: 200 kW x 6 h x 80% = 960 kWh, as if
    inverter 2 had produced like inverter 1."""
    inv_day = {1: {"cf_pct": 80.0, "energy_kwh": 480.0}}      # inverter 2: no row
    summary = {"alpha array": {"avg_cf_pct": 80.0, "sun_hours": 6.0,
                               "inverter_count": 2, "inverters_reporting": 1,
                               "energy_kwh": 480.0}}
    cov = kpi.site_actual_and_coverage(REGISTRY, inv_day, summary)
    assert cov["actual_kwh"] == pytest.approx(480.0)
    assert cov["reporting_kw"] == 100.0 and cov["registry_kw"] == 200.0
    assert cov["complete"] is False
    # Without a capacity split the gap stays unknown.
    out = kpi.kpi_values(cov["actual_kwh"], expected_kwh=900.0, ppa_rate=0.12,
                         complete=cov["complete"])
    assert out["yield_gap_kwh"] is None and out["yield_gap_usd"] is None, \
        "a partial sum against a whole-site expectation is a comms outage, not a gap"
    # With it, the reporting half is screened against HALF the expectation:
    # 480 - 900 x 100/200 = +30, never 480 - 900 = -420 of "lost" generation.
    out = kpi.kpi_values(cov["actual_kwh"], 900.0, 0.12, cov["complete"],
                         cov["reporting_kw"], cov["registry_kw"])
    assert out["yield_gap_kwh"] == pytest.approx(30.0)
    assert out["yield_gap_usd"] == pytest.approx(3.6)


def test_partial_site_shortfall_is_still_visible():
    """Lakeside SD, 2026-11-04: 375 of 425 kW reporting, 618 kWh against 1358
    expected. The NULL rule hid the site from curtailment for every day the
    50 kW inverter stayed silent; the reporting part was itself 54 % short."""
    out = kpi.kpi_values(618.0, 1358.0, 0.05, False, 375.0, 425.0)
    assert out["yield_gap_kwh"] == pytest.approx(618.0 - 1358.0 * 375 / 425, abs=0.01)
    assert out["yield_gap_kwh"] < 0


@pytest.mark.parametrize("rep,reg", [(0.0, 425.0), (None, 425.0), (375.0, 0.0),
                                     (375.0, None), (500.0, 425.0)])
def test_partial_site_without_a_usable_split_stays_unknown(rep, reg):
    out = kpi.kpi_values(300.0, 1000.0, 0.1, False, rep, reg)
    assert out["yield_gap_kwh"] is None and out["yield_gap_usd"] is None


def test_null_cf_inverter_row_is_unknown_not_zero():
    inv_day = {1: {"cf_pct": 80.0, "energy_kwh": 480.0},
               2: {"cf_pct": None, "energy_kwh": None}}      # ingest stores unknown as NULL
    cov = kpi.site_actual_and_coverage(REGISTRY, inv_day, {})
    assert cov["complete"] is False
    assert cov["actual_kwh"] == pytest.approx(480.0)


def test_site_with_no_telemetry_has_null_actual_not_zero():
    """No inverter row and no summary row: the old SUM(COALESCE(..., 0)) was 0."""
    cov = kpi.site_actual_and_coverage(REGISTRY, {}, {})
    assert cov["actual_kwh"] is None
    out = kpi.kpi_values(None, expected_kwh=900.0, ppa_rate=0.12, complete=cov["complete"])
    assert out == {"performance_ratio": None, "yield_gap_kwh": None, "yield_gap_usd": None}


def test_legacy_summary_row_reporting_fewer_inverters_is_incomplete():
    summary = {"alpha array": {"avg_cf_pct": 80.0, "sun_hours": 6.0,
                               "inverter_count": 2, "inverters_reporting": 1,
                               "energy_kwh": None}}
    cov = kpi.site_actual_and_coverage(REGISTRY, {}, summary)
    assert cov["complete"] is False
    # 100 kW (the reporting half) x 6 h x 80 %
    assert cov["actual_kwh"] == pytest.approx(480.0)


def test_array_with_no_summary_row_makes_the_site_incomplete():
    reg = REGISTRY + [{"inverter_id": 3, "name": "Beta Array", "rated_kw": 50.0}]
    summary = {"alpha array": {"avg_cf_pct": 80.0, "sun_hours": 6.0,
                               "inverter_count": 2, "inverters_reporting": 2,
                               "energy_kwh": None}}
    cov = kpi.site_actual_and_coverage(reg, {}, summary)
    assert cov["complete"] is False
    assert cov["registry_kw"] == 250.0 and cov["reporting_kw"] == 200.0


def test_en_dash_site_names_still_join():
    reg = [{"inverter_id": 1, "name": "City of X – Service Yard", "rated_kw": 100.0}]
    summary = {kpi._norm_name("City of X - Service  Yard"):
               {"avg_cf_pct": 50.0, "sun_hours": 8.0, "inverter_count": 1,
                "inverters_reporting": 1, "energy_kwh": None}}
    cov = kpi.site_actual_and_coverage(reg, {}, summary)
    assert cov["actual_kwh"] == pytest.approx(400.0) and cov["complete"] is True


def test_legacy_row_without_coverage_column_is_unverifiable_not_complete():
    summary = {"alpha array": {"avg_cf_pct": 80.0, "sun_hours": 6.0,
                               "inverter_count": 2, "inverters_reporting": None,
                               "energy_kwh": None}}
    cov = kpi.site_actual_and_coverage(REGISTRY, {}, summary)
    assert cov["complete"] is None
    out = kpi.kpi_values(cov["actual_kwh"], 900.0, 0.12, cov["complete"])
    assert out["yield_gap_kwh"] == pytest.approx(960.0 - 900.0)   # legacy behaviour kept


def test_unknown_expected_and_rate_are_null():
    out = kpi.kpi_values(500.0, expected_kwh=None, ppa_rate=None, complete=True)
    assert out == {"performance_ratio": None, "yield_gap_kwh": None, "yield_gap_usd": None}
    out = kpi.kpi_values(500.0, expected_kwh=400.0, ppa_rate=None, complete=True)
    assert out["yield_gap_kwh"] == 100.0 and out["yield_gap_usd"] is None


# cf_report_lib.compute_cf_daily_summary emits the two fields.

@pytest.fixture(scope="module")
def cf_lib():
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "modules" / "om-manager"))
    return importlib.import_module("lib.cf_report_lib")


def test_compute_cf_daily_summary_reports_coverage(cf_lib):
    inverters = [
        {"hardwareId": 1, "siteId": 91008, "ratedKw": 100.0},
        {"hardwareId": 2, "siteId": 91008, "ratedKw": 100.0},
    ]
    # inverter 2 returned nothing at all (None every hour); inverter 1 ran.
    hourly = {1: [None, 50.0, 80.0, None], 2: [None, None, None, None]}
    out = cf_lib.compute_cf_daily_summary(inverters, hourly, "2026-11-01")
    (row,) = out.values()
    assert row["inverter_count"] == 2
    assert row["inverters_reporting"] == 1
    assert row["energy_kwh"] == pytest.approx((50.0 + 80.0) * 100.0 / 100.0)


def test_compute_cf_daily_summary_unknown_rating_makes_energy_unknown(cf_lib):
    inverters = [{"hardwareId": 1, "siteId": 91008, "ratedKw": None}]
    out = cf_lib.compute_cf_daily_summary(inverters, {1: [10.0, 20.0]}, "2026-11-01")
    (row,) = out.values()
    assert row["energy_kwh"] is None and row["inverters_reporting"] == 1


# ── item 2: a missed KPI day heals; no sites exits 2 ────────────────────────

class _FixedToday(date):
    @classmethod
    def today(cls):
        return cls(2026, 11, 10)


def test_default_run_recomputes_a_trailing_window(monkeypatch):
    monkeypatch.setattr(kpi, "date", _FixedToday)
    calls = []

    def fake_daily(d, dry_run=False, health=None, require_sites=False):
        calls.append((d, require_sites))
        return []

    monkeypatch.setattr(kpi, "populate_daily", fake_daily)
    monkeypatch.setattr(kpi, "RunHealth", kpi.RunHealth)
    rc = kpi.main([])
    days = [c[0] for c in calls]
    assert days == [date(2026, 11, 10) - timedelta(days=i) for i in range(7, 0, -1)]
    assert [d for d, req in calls if req] == [date(2026, 11, 9)], \
        "only yesterday is REQUIRED to have data; older gaps are what the window retries"
    assert rc == 0


def test_explicit_date_is_just_that_day(monkeypatch):
    calls = []
    monkeypatch.setattr(kpi, "populate_daily",
                        lambda d, dry_run=False, health=None, require_sites=False:
                        calls.append((d, require_sites)) or [])
    kpi.main(["--date", "2026-11-03"])
    assert calls == [(date(2026, 11, 3), True)]


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, params=None):
        return None

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class _Conn:
    def __init__(self, rows):
        self._rows = rows

    def cursor(self):
        return _Cur(self._rows)

    def commit(self):
        pass

    def close(self):
        pass


def test_target_date_with_no_sites_exits_2(monkeypatch, capsys):
    monkeypatch.setattr(kpi, "get_connection", lambda *_a, **_k: _Conn([]))
    monkeypatch.setattr(kpi, "_provider_actuals", lambda *a, **k: [])
    rc = kpi.main(["--date", "2026-11-03"])
    out = capsys.readouterr().out
    assert rc == 2
    assert "no site has CF data for 2026-11-03" in out
    assert "Exit codes:" in out          # the convention is printed for the reviewing LLM


def test_target_date_with_sites_exits_0(monkeypatch):
    monkeypatch.setattr(kpi, "get_connection",
                        lambda *_a, **_k: _Conn([{"site_id": 1, "project_co": "Alpha LLC"}]))
    monkeypatch.setattr(kpi, "_compute_site_kpi", lambda *a, **k: None)
    monkeypatch.setattr(kpi, "_provider_actuals", lambda *a, **k: [])
    assert kpi.main(["--date", "2026-11-03", "--dry-run"]) == 0


# ── item 6 + 8: provider actuals sum per entity; auth failure is not "no data" ──

class _Binding:
    role = "primary"

    def __init__(self, site, project_co, provider, ext):
        self.site_name, self.project_co, self.provider = site, project_co, provider
        self.external_site_id, self.credential_ref = ext, None


class _Provider:
    def __init__(self, behaviour):
        from core.providers.monitoring.capabilities import Capability
        self.capabilities = frozenset({Capability.ENERGY_DAILY})
        self._behaviour = behaviour

    def get_energy_production(self, ext_id, start, end, granularity="daily"):
        b = self._behaviour[ext_id]
        if isinstance(b, Exception):
            raise b
        return b


class _WriteConn:
    def __init__(self, sink):
        self.sink = sink
        self._last = ""

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self._last = sql
        if "INSERT INTO performance_kpi_daily" in sql:
            self.sink.append(params)

    def fetchone(self):
        return {"site_id": 7}

    def commit(self):
        pass

    def close(self):
        pass


def _patch_providers(monkeypatch, bindings, behaviour):
    import core.providers.monitoring.factory as factory
    import core.providers.monitoring.resolver as resolver
    monkeypatch.setattr(resolver, "all_bindings", lambda: bindings)
    monkeypatch.setattr(factory, "get_monitoring_provider",
                        lambda name, **k: _Provider(behaviour))
    writes: list = []
    monkeypatch.setattr(kpi, "get_connection", lambda *_a, **_k: _WriteConn(writes))
    return writes


def test_two_bindings_for_one_entity_are_summed_not_overwritten(monkeypatch):
    day = "2026-11-03"
    bindings = [_Binding("Roof A", "Alpha LLC", "enphase", "A1"),
                _Binding("Roof B", "Alpha LLC", "enphase", "B1")]
    behaviour = {"A1": [{"timestamp": day, "energy_kwh": 40.0}],
                 "B1": [{"timestamp": day, "energy_kwh": 25.5}]}
    writes = _patch_providers(monkeypatch, bindings, behaviour)
    out = kpi._provider_actuals(date(2026, 11, 3))
    assert len(out) == 1 and out[0]["actual_kwh"] == pytest.approx(65.5)
    assert len(writes) == 1 and writes[0][2] == pytest.approx(65.5)


def test_one_binding_without_a_value_leaves_the_entity_unknown(monkeypatch):
    day = "2026-11-03"
    bindings = [_Binding("Roof A", "Alpha LLC", "enphase", "A1"),
                _Binding("Roof B", "Alpha LLC", "enphase", "B1")]
    behaviour = {"A1": [{"timestamp": day, "energy_kwh": 40.0}], "B1": []}
    writes = _patch_providers(monkeypatch, bindings, behaviour)
    assert kpi._provider_actuals(date(2026, 11, 3)) == []
    assert writes == [], "a partial sum is a lower bound and must not be stored"


def test_every_provider_fetch_failing_is_degraded(monkeypatch):
    from core.providers.monitoring.errors import ProviderAuthError
    bindings = [_Binding("Roof A", "Alpha LLC", "enphase", "A1"),
                _Binding("Home", "Beta LLC", "tesla", "T1")]
    behaviour = {"A1": ProviderAuthError("401"), "T1": ProviderAuthError("401")}
    writes = _patch_providers(monkeypatch, bindings, behaviour)
    health = kpi.RunHealth("kpi")
    assert kpi._provider_actuals(date(2026, 11, 3), health=health) == []
    assert writes == []
    assert health.exit_code() == 2
    assert any("every non-AlsoEnergy energy fetch failed" in r for r in health.reasons)


def test_one_failing_provider_out_of_two_is_not_degraded(monkeypatch):
    from core.providers.monitoring.errors import ProviderAuthError
    day = "2026-11-03"
    bindings = [_Binding("Roof A", "Alpha LLC", "enphase", "A1"),
                _Binding("Home", "Beta LLC", "tesla", "T1")]
    behaviour = {"A1": ProviderAuthError("401"),
                 "T1": [{"timestamp": day, "energy_kwh": 12.0}]}
    _patch_providers(monkeypatch, bindings, behaviour)
    health = kpi.RunHealth("kpi")
    out = kpi._provider_actuals(date(2026, 11, 3), health=health)
    assert [o["project_co"] for o in out] == ["Beta LLC"]
    assert health.exit_code() == 0


def test_sum_entity_actuals_table():
    ok = [{"binding": "a", "kwh": 1.5, "error": None}, {"binding": "b", "kwh": 2.0, "error": None}]
    assert kpi.sum_entity_actuals(ok) == (3.5, "")
    assert kpi.sum_entity_actuals([]) == (None, "no bindings")
    total, why = kpi.sum_entity_actuals(ok + [{"binding": "c", "kwh": None, "error": "boom"}])
    assert total is None and "c: boom" in why
    assert kpi.sum_entity_actuals([{"binding": "z", "kwh": 0.0, "error": None}]) == (0.0, ""), \
        "a measured zero is a value"
