"""
Phase 15, Step 3 — Test that expected_vs_actual() sources offset actuals from
telemetry (performance_kpi_daily) instead of billing (ppa_invoices), and adds
an actual_basis field per row.
"""
import os
import sys
from datetime import date
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_PORT", "15433")
os.environ.setdefault("DB_PASSWORD", "sipp_local")

from unittest.mock import patch

from db.connection import get_connection
from core.finance.performance_report import expected_vs_actual
from core.portfolio import is_offset_entity

# Bucket D (dual-target §6): seeds and cleans ppa_invoices / performance_kpi_daily
# — ppa_invoices is financially load-bearing, so this suite is local-only
# permanently, even under --allow-cloud-writes.
from tests.target import financial_writes_local_only  # noqa: E402

pytestmark = financial_writes_local_only(
    "seeds and cleans ppa_invoices / performance_kpi_daily")
_SENTINEL = "__SMOKE__"
_OFFSET_LLC = f"{_SENTINEL}_offset_llc"
_PPA_LLC = f"{_SENTINEL}_ppa_llc"
_OFFSET_SITE = 9901
_PPA_SITE = 9902


def _is_offset_patched(llc: str) -> bool:
    """Treat __SMOKE__offset_llc as offset, delegate to real function otherwise."""
    if llc == _OFFSET_LLC:
        return True
    return is_offset_entity(llc)


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    for schema in ("om", "ar"):
        try:
            with get_connection(schema) as conn:
                conn.execute("DELETE FROM performance_kpi_daily WHERE site_id = ANY(%s)",
                             ([_OFFSET_SITE, _PPA_SITE],))
                conn.execute("DELETE FROM performance_baseline WHERE site_id = ANY(%s)",
                             ([_OFFSET_SITE, _PPA_SITE],))
                conn.execute("DELETE FROM site_registry WHERE site_id = ANY(%s)",
                             ([_OFFSET_SITE, _PPA_SITE],))
        except Exception:
            pass
    try:
        with get_connection("ar") as conn:
            conn.execute("DELETE FROM ppa_invoices WHERE project_co = ANY(%s)",
                         ([_OFFSET_LLC, _PPA_LLC],))
    except Exception:
        pass


def _seed():
    """Seed synthetic sites and data."""
    with get_connection("om") as conn:
        conn.execute(
            "INSERT INTO site_registry (site_id, project_co, system_kw_dc) "
            "VALUES (%s, %s, 100) ON CONFLICT (site_id) DO UPDATE SET project_co=%s",
            (_OFFSET_SITE, _OFFSET_LLC, _OFFSET_LLC))
        conn.execute(
            "INSERT INTO site_registry (site_id, project_co, system_kw_dc) "
            "VALUES (%s, %s, 100) ON CONFLICT (site_id) DO UPDATE SET project_co=%s",
            (_PPA_SITE, _PPA_LLC, _PPA_LLC))
        # Baseline for both (so they appear in expected)
        for sid in (_OFFSET_SITE, _PPA_SITE):
            for m in range(1, 13):
                try:
                    conn.execute(
                        "INSERT INTO performance_baseline (site_id, month, p50_kwh, p90_kwh) "
                        "VALUES (%s, %s, 10000, 8500) "
                        "ON CONFLICT (site_id, month) DO UPDATE SET p50_kwh = 10000",
                        (sid, m))
                except Exception:
                    pass
    # Telemetry data for offset site
    with get_connection("om") as conn:
        conn.execute(
            "INSERT INTO performance_kpi_daily (site_id, report_date, actual_kwh, expected_kwh) "
            "VALUES (%s, %s, 500, 10000)",
            (_OFFSET_SITE, date(2026, 5, 15)))
    # Billing data for PPA site
    with get_connection("ar") as conn:
        conn.execute(
            "INSERT INTO ppa_invoices (project_co, customer, invoice_year, invoice_month, kwh_usage, total_amount, pdf_path, scanned_at) "
            "VALUES (%s, 'TestCustomer', 2026, 5, 9500, 1234.56, '/tmp/test.pdf', NOW())",
            (_PPA_LLC,))


class TestExpectedVsActualOffset:
    """Offset LLCs source actuals from telemetry, PPA from billing."""

    @patch("core.finance.performance_report.is_offset_entity", _is_offset_patched)
    def test_offset_actual_basis_is_telemetry(self):
        """Offset LLC rows with actual data get actual_basis='telemetry'."""
        _seed()
        r = expected_vs_actual([_OFFSET_LLC], months=3, end=date(2026, 6, 1))
        may_rows = [row for row in r["rows"]
                     if row["project_co"] == _OFFSET_LLC and row["month"] == 5]
        assert len(may_rows) == 1
        row = may_rows[0]
        # actual_kwh = 500 (from telemetry SUM for that month)
        assert row["actual_kwh"] == 500.0
        assert row["actual_basis"] == "telemetry"

    def test_ppa_actual_basis_is_billing(self):
        """PPA LLC rows with actual data get actual_basis='billing'."""
        _seed()
        r = expected_vs_actual([_PPA_LLC], months=3, end=date(2026, 6, 1))
        may_rows = [row for row in r["rows"]
                     if row["project_co"] == _PPA_LLC and row["month"] == 5]
        assert len(may_rows) == 1
        row = may_rows[0]
        assert row["actual_kwh"] == 9500.0
        assert row["actual_basis"] == "billing"

    @patch("core.finance.performance_report.is_offset_entity", _is_offset_patched)
    def test_offset_llc_discovered_without_baseline(self):
        """Offset LLC appears in output even without baseline rows (discovered
        from site_registry via is_offset_entity)."""
        # Just seed the site, no baseline
        with get_connection("om") as conn:
            conn.execute(
                "INSERT INTO site_registry (site_id, project_co, system_kw_dc) "
                "VALUES (%s, %s, 100) ON CONFLICT (site_id) DO UPDATE SET project_co=%s",
                (_OFFSET_SITE, _OFFSET_LLC, _OFFSET_LLC))
        r = expected_vs_actual([_OFFSET_LLC], months=3)
        assert _OFFSET_LLC in r["totals"]
        # All rows should have None actual (no data)
        h_rows = [row for row in r["rows"] if row["project_co"] == _OFFSET_LLC]
        assert len(h_rows) == 3
        for row in h_rows:
            assert row["actual_basis"] is None

    def test_guarantee_compliance_excludes_offset(self):
        """guarantee_compliance() returns no rows for offset-only LLCs
        (no guarantee rows exist for offset entities)."""
        from core.finance.performance_report import guarantee_compliance
        r = guarantee_compliance([_OFFSET_LLC])
        assert r == []