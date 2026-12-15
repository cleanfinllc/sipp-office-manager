"""``run_trueup`` must survive the row shapes the database actually returns.

Run #1755 (2026-10-01) died with ``TypeError: unsupported operand type(s) for
-: 'float' and 'str'``. ``fetch_and_trueup`` passed ``logger_kwh=None`` for a
site with meter data but no logger kWh; that dropped ``run_trueup`` into auto
mode, which tuple-unpacked RealDictRow rows (``for sid, llc, log_kwh in rows``)
and so got the dict's KEYS — ``log_kwh == "logger_kwh"``.

These fakes return dicts and ``Decimal`` sums, as psycopg2's RealDictCursor
does, not the tuples of floats the original code assumed.
"""
from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules/meter-trueup/scripts/run_meter_trueup.py"


def _load():
    spec = importlib.util.spec_from_file_location("rmt_rowtypes", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Conn:
    def __init__(self, calls):
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.calls.append(sql)
        self._sql = sql
        return self

    def fetchone(self):
        if "fact_ppa_revenue" in self._sql:
            return {"coalesce": Decimal("1200.5")}
        return {"project_co": "Alpha LLC"}

    def fetchall(self):
        return [{"site_id": 1, "project_co": "Alpha LLC",
                 "logger_kwh": Decimal("1000")}]


def _patch(mod, calls):
    mod.get_connection = lambda *_a, **_k: _Conn(calls)


def test_site_with_meter_but_no_logger_stays_a_single_site_result():
    mod = _load()
    calls: list = []
    _patch(mod, calls)
    out = mod.run_trueup(site_id=7, period_year=2026, period_month=9,
                         logger_kwh=None, meter_kwh=500.0, dry_run=True)
    assert len(out) == 1
    assert out[0]["site_id"] == 7
    assert out[0]["logger_kwh"] == 0
    assert out[0]["meter_kwh"] == 500.0
    # It must not have fanned out into the portfolio-wide auto query.
    assert not any("performance_kpi_daily" in c for c in calls)


def test_auto_mode_reads_dict_rows_and_decimal_sums():
    mod = _load()
    _patch(mod, [])
    out = mod.run_trueup(site_id=None, period_year=2026, period_month=9,
                         logger_kwh=None, meter_kwh=None, dry_run=True)
    assert out == [{
        "site_id": 1, "project_co": "Alpha LLC",
        "period_year": 2026, "period_month": 9,
        "logger_kwh": 1000.0, "meter_kwh": 1200.5,
        "variance_kwh": 200.5, "variance_pct": 20.05,
        "logger_days": None,     # added with the NULL-variance fix (WS10-12)
    }]
