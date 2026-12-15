"""A2 — KPI populator accept tests.

These test ``scripts/populate_performance_kpi.py``, which is the only writer of
``performance_kpi_daily`` (``scheduler.py`` runs it; ``infra/gcp/__main__.py``
schedules it as ``sipp-kpi-compute``).

They previously imported ``core/monitoring/kpi_populator.py``, a second
implementation that selected ``site_id``/``actual_kwh``/``expected_kwh`` from
``cf_daily_summary`` — none of which are columns on that table (it keys on
``ae_site_name`` and stores ``sun_hours``/``avg_cf_pct``). Every call raised,
a blanket ``except`` swallowed it, and the function returned ``[]``. All three
tests passed against that empty list, so they asserted nothing. The module has
been deleted; these tests now seed a synthetic site and assert real numbers.

Everything is seeded on a date no real CF data covers, so ``populate_daily``
sees exactly one site and the live-write test cannot upsert over tenant rows.
Teardown removes only the rows the fixture inserted.
"""
import importlib.util
import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from db.connection import get_connection

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _load_populator():
    """Import scripts/populate_performance_kpi.py without putting scripts/ on sys.path."""
    path = os.path.join(ROOT, "scripts", "populate_performance_kpi.py")
    spec = importlib.util.spec_from_file_location("_kpi_populator_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Fixed synthetic inputs. Chosen so every derived value is exact in binary
# floating point and can be asserted without a tolerance.
TEST_LLC = "ZZ_TEST_KPI_LLC"
TEST_AE_SITE = "ZZ Test KPI Site"
TEST_DATE = date(2020, 6, 15)      # June 2020 — 30 days, no real cf_daily_summary rows
RATED_KW = 100.0
SUN_HOURS = 5.0
AVG_CF_PCT = 80.0
WA_MONTHLY_KWH = 9000.0            # → 300.0/day
P50_MONTHLY_KWH = 6000.0           # → 200.0/day, must lose to WA
PPA_RATE = 0.15

EXPECTED_ACTUAL_KWH = RATED_KW * SUN_HOURS * AVG_CF_PCT / 100.0   # 400.0
EXPECTED_WA_DAILY = WA_MONTHLY_KWH / 30                            # 300.0
EXPECTED_P50_DAILY = P50_MONTHLY_KWH / 30                          # 200.0
EXPECTED_UPTIME = 85.0                                             # AVG(90, 80)


def _delete_seed(conn, site_id=None):
    """Remove every row the fixture may have inserted, in FK-safe order."""
    if site_id is not None:
        conn.execute("DELETE FROM performance_kpi_daily WHERE site_id = %s", (site_id,))
        conn.execute("DELETE FROM performance_baseline WHERE site_id = %s", (site_id,))
        conn.execute("DELETE FROM inverter_registry WHERE site_id = %s", (site_id,))
    conn.execute("DELETE FROM cf_daily_summary WHERE ae_site_name = %s", (TEST_AE_SITE,))
    conn.execute("DELETE FROM weather_adjusted_baseline WHERE project_co = %s", (TEST_LLC,))
    conn.execute("DELETE FROM ppa_rate_schedule WHERE project_co = %s", (TEST_LLC,))
    conn.execute("DELETE FROM site_uptime_daily WHERE project_co = %s", (TEST_LLC,))
    conn.execute("DELETE FROM site_registry WHERE project_co = %s", (TEST_LLC,))
    conn.commit()


@pytest.fixture
def synthetic_site(cloud_db_env):
    """Seed one site with CF data, both baselines, a PPA rate and measured uptime.

    DUAL-TARGET: `cloud_db_env` points DB_* at the cloud-sql-proxy under
    cloud target before `get_connection()` runs below — without it this fell
    through to the local-only port 15433 (`Connection refused`), found live
    2026-08-22.
    """
    from tests.target import assert_writes_allowed
    assert_writes_allowed("test_kpi_populator seeds site_registry/performance/uptime rows")
    conn = get_connection("om")
    try:
        # Clear any leftovers from an interrupted earlier run.
        row = conn.execute(
            "SELECT site_id FROM site_registry WHERE project_co = %s", (TEST_LLC,)
        ).fetchone()
        _delete_seed(conn, row["site_id"] if row else None)

        site_id = conn.execute(
            "INSERT INTO site_registry (project_co, short_name, region, system_kw_dc, "
            "ppa_rate_per_kwh) VALUES (%s, %s, %s, %s, %s) RETURNING site_id",
            (TEST_LLC, "ZZ Test", "CA", RATED_KW, PPA_RATE),
        ).fetchone()["site_id"]

        conn.execute(
            "INSERT INTO inverter_registry (site_id, ae_site_name, ae_inverter_name, rated_kw) "
            "VALUES (%s, %s, %s, %s)",
            (site_id, TEST_AE_SITE, "INV1", RATED_KW),
        )
        conn.execute(
            "INSERT INTO cf_daily_summary (ae_site_name, report_date, avg_cf_pct, sun_hours, "
            "inverter_count) VALUES (%s, %s, %s, %s, %s)",
            (TEST_AE_SITE, TEST_DATE.isoformat(), AVG_CF_PCT, SUN_HOURS, 1),
        )
        conn.execute(
            "INSERT INTO weather_adjusted_baseline (project_co, year, month, wa_expected_kwh) "
            "VALUES (%s, %s, %s, %s)",
            (TEST_LLC, TEST_DATE.year, TEST_DATE.month, WA_MONTHLY_KWH),
        )
        conn.execute(
            "INSERT INTO performance_baseline (site_id, month, p50_kwh) VALUES (%s, %s, %s)",
            (site_id, TEST_DATE.month, P50_MONTHLY_KWH),
        )
        conn.execute(
            "INSERT INTO ppa_rate_schedule (project_co, effective_date, base_rate_per_kwh) "
            "VALUES (%s, %s, %s)",
            (TEST_LLC, date(2020, 1, 1), PPA_RATE),
        )
        # Two monitoring sites under one project company — availability is their
        # unweighted average, so a single-row seed would not prove the AVG().
        for monitoring_site, pct in ((f"{TEST_AE_SITE} A", 90.0), (f"{TEST_AE_SITE} B", 80.0)):
            conn.execute(
                "INSERT INTO site_uptime_daily (monitoring_site, project_co, report_date, "
                "uptime_pct) VALUES (%s, %s, %s, %s)",
                (monitoring_site, TEST_LLC, TEST_DATE, pct),
            )
        conn.commit()
        yield site_id
    finally:
        try:
            row = conn.execute(
                "SELECT site_id FROM site_registry WHERE project_co = %s", (TEST_LLC,)
            ).fetchone()
            _delete_seed(conn, row["site_id"] if row else None)
        finally:
            conn.close()


class TestKPIPopulator:
    """Accept tests for A2 — populate_daily."""

    def test_kpi_rows_computed(self, synthetic_site):
        """actual/expected/PR/gap/usd/availability all match the seeded inputs."""
        kpi = _load_populator()
        results = kpi.populate_daily(TEST_DATE, dry_run=True)

        mine = [r for r in results if r["site_id"] == synthetic_site]
        assert len(mine) == 1, f"expected exactly one row for the synthetic site, got {mine}"
        entry = mine[0]

        assert entry["actual_kwh"] == pytest.approx(EXPECTED_ACTUAL_KWH)
        assert entry["expected_kwh"] == pytest.approx(EXPECTED_WA_DAILY)
        assert entry["performance_ratio"] == pytest.approx(
            EXPECTED_ACTUAL_KWH / EXPECTED_WA_DAILY, abs=1e-4
        )
        assert entry["yield_gap_kwh"] == pytest.approx(EXPECTED_ACTUAL_KWH - EXPECTED_WA_DAILY)
        assert entry["yield_gap_usd"] == pytest.approx(
            (EXPECTED_ACTUAL_KWH - EXPECTED_WA_DAILY) * PPA_RATE
        )
        # Measured, not derived. A PR of 1.33 must not become 100% availability.
        assert entry["availability_pct"] == pytest.approx(EXPECTED_UPTIME)

    def test_wa_preferred_over_p50(self, synthetic_site):
        """Both baselines present → expected uses weather_adjusted_baseline."""
        kpi = _load_populator()
        entry = [r for r in kpi.populate_daily(TEST_DATE, dry_run=True)
                 if r["site_id"] == synthetic_site][0]
        assert entry["expected_kwh"] == pytest.approx(EXPECTED_WA_DAILY)
        assert entry["expected_kwh"] != pytest.approx(EXPECTED_P50_DAILY)

    def test_p50_fallback_when_no_wa(self, synthetic_site):
        """Drop the WA row → expected falls back to performance_baseline p50."""
        kpi = _load_populator()
        conn = get_connection("om")
        try:
            conn.execute(
                "DELETE FROM weather_adjusted_baseline WHERE project_co = %s", (TEST_LLC,)
            )
            conn.commit()
        finally:
            conn.close()

        entry = [r for r in kpi.populate_daily(TEST_DATE, dry_run=True)
                 if r["site_id"] == synthetic_site][0]
        assert entry["expected_kwh"] == pytest.approx(EXPECTED_P50_DAILY)

    def test_availability_null_without_uptime_report(self, synthetic_site):
        """No site_uptime_daily coverage → availability_pct is NULL, never a guess."""
        kpi = _load_populator()
        conn = get_connection("om")
        try:
            conn.execute("DELETE FROM site_uptime_daily WHERE project_co = %s", (TEST_LLC,))
            conn.commit()
        finally:
            conn.close()

        entry = [r for r in kpi.populate_daily(TEST_DATE, dry_run=True)
                 if r["site_id"] == synthetic_site][0]
        assert entry["availability_pct"] is None

    def test_dry_run_writes_nothing(self, synthetic_site):
        """A dry run must leave performance_kpi_daily untouched."""
        kpi = _load_populator()
        kpi.populate_daily(TEST_DATE, dry_run=True)
        conn = get_connection("om")
        try:
            n = conn.execute(
                "SELECT COUNT(*) AS n FROM performance_kpi_daily WHERE site_id = %s",
                (synthetic_site,),
            ).fetchone()["n"]
        finally:
            conn.close()
        assert n == 0

    def test_idempotent_rerun(self, synthetic_site):
        """Run twice live: one row, identical values (UPSERT on site_id+report_date)."""
        kpi = _load_populator()
        kpi.populate_daily(TEST_DATE, dry_run=False)
        conn = get_connection("om")
        try:
            first = conn.execute(
                "SELECT actual_kwh, expected_kwh, performance_ratio, availability_pct, "
                "yield_gap_kwh, yield_gap_usd FROM performance_kpi_daily "
                "WHERE site_id = %s AND report_date = %s",
                (synthetic_site, TEST_DATE),
            ).fetchall()
            assert len(first) == 1, f"expected one row after first run, got {len(first)}"

            kpi.populate_daily(TEST_DATE, dry_run=False)
            second = conn.execute(
                "SELECT actual_kwh, expected_kwh, performance_ratio, availability_pct, "
                "yield_gap_kwh, yield_gap_usd FROM performance_kpi_daily "
                "WHERE site_id = %s AND report_date = %s",
                (synthetic_site, TEST_DATE),
            ).fetchall()
            assert len(second) == 1, f"not idempotent: {len(second)} rows after rerun"
            assert dict(first[0]) == dict(second[0])
            assert first[0]["actual_kwh"] == pytest.approx(EXPECTED_ACTUAL_KWH)
        finally:
            conn.close()
