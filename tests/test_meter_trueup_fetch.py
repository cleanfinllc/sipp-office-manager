"""
Tests for D3 Meter-vs-Telemetry Integrity Watchdog.

Named tests per work order:
  test_fetch_meter_parsing       — canned PT hardware+bin payloads → site meter kWh
  test_trueup_skips_unmapped_site — site without AE mapping → SKIPPED logged
  test_invoice_crosscheck_rollup  — seeded invoices vs seeded meter rows
"""
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Ensure local DB for tests
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_PORT", "15433")
os.environ.setdefault("DB_PASSWORD", "sipp_local")

from db.connection import get_connection

# meter-trueup has a hyphen — import via sys.path
sys.path.insert(0, str(PROJECT_ROOT / "modules" / "meter-trueup" / "scripts"))
import fetch_meter_readings as fmr
from fetch_meter_readings import invoice_crosscheck

# Bucket D (dual-target §6): seeds and cleans ppa_invoices / meter_trueup /
# site_registry — ppa_invoices is financially load-bearing, so this suite is
# local-only permanently, even under --allow-cloud-writes.
from tests.target import financial_writes_local_only  # noqa: E402
from tests.support.aio import run_coro

pytestmark = financial_writes_local_only(
    "seeds and cleans ppa_invoices / meter_trueup / site_registry")
# ---------------------------------------------------------------------------
# Sentinel for test data cleanup
# ---------------------------------------------------------------------------
_SENTINEL = "__SMOKE__"


# ---------------------------------------------------------------------------
# test_fetch_meter_parsing
# ---------------------------------------------------------------------------

class TestFetchMeterParsing:
    """Canned PT payloads (LIVE shapes, 2026-06-12) -> parsed meter kWh.

    The parsing moved into the provider layer with the fetch itself:
    parse_site_devices (PM extraction, field precedence) and
    query_meter_month (BinMonth Diff) in alsoenergy_client — one definition
    for meter-trueup and every other consumer.
    """

    def test_find_revenue_meters_from_hardware(self):
        """functionCode 'PM' + fieldsArchived; multi-meter sites return all
        PMs (summing only the first under-read Entity5 by ~2x)."""
        from core.providers.monitoring.alsoenergy_client import parse_site_devices
        canned_hardware = [
            {"id": 101, "name": "SMA Inverter 1", "functionCode": "PV",
             "fieldsArchived": ["KWHnet", "KW"]},
            {"id": 202, "name": "Elkor Production Meter POI#1", "functionCode": "PM",
             "fieldsArchived": ["KWHnet", "KW", "KVAR"]},
            {"id": 203, "name": "Elkor Production Meter POI#2", "functionCode": "PM",
             "fieldsArchived": ["KWHdel", "KW"]},
        ]
        _, meters = parse_site_devices(999, canned_hardware)
        assert len(meters) == 2, "multi-POI sites must return ALL meters"
        assert meters[0]["hardwareId"] == 202 and meters[0]["energyField"] == "KWHnet"
        assert meters[1]["hardwareId"] == 203 and meters[1]["energyField"] == "KWHdel"

    @staticmethod
    def _fake_session(response_json, status=200):
        class _Resp:
            def __init__(self):
                self.status = status
            async def json(self, content_type=None):
                return response_json
            async def text(self):
                return "err"
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
        class _Session:
            def post(self, url, params=None, json=None, headers=None):
                return _Resp()
        return _Session()

    def test_query_meter_month_from_bin_data(self):
        """Canned BinMonth response {"items": [{"data": [kwh]}]}. Validation
        anchor: Crestline May-2026 meter diff == billed invoice exactly."""
        from core.providers.monitoring.alsoenergy_client import query_meter_month
        canned = {
            "info": [{"hardwareId": 202, "name": "KWHnet", "units": "KilowattHours"}],
            "items": [{"timestamp": "2026-05-01T00:00:00-07:00", "data": [71480.25]}],
        }
        out = run_coro(query_meter_month(
            self._fake_session(canned), "tok", 999,
            [{"hardwareId": 202, "energyField": "KWHnet", "name": "POI#1"}],
            2026, 5))
        assert out == {202: 71480.25}

    def test_query_meter_month_empty_bins_returns_none(self):
        """Empty items -> None (no reading fabricated — unknown is not zero)."""
        from core.providers.monitoring.alsoenergy_client import query_meter_month
        out = run_coro(query_meter_month(
            self._fake_session({"items": []}), "tok", 999,
            [{"hardwareId": 202, "energyField": "KWHnet", "name": "POI#1"}],
            2026, 5))
        assert out == {202: None}

    def test_no_meter_device_yields_no_meters(self):
        from core.providers.monitoring.alsoenergy_client import parse_site_devices
        _, meters = parse_site_devices(999, [
            {"id": 101, "name": "SMA Inverter 1", "functionCode": "PV",
             "fieldsArchived": ["KWHnet"]},
        ])
        assert meters == []


# ---------------------------------------------------------------------------
# test_trueup_skips_unmapped_site
# ---------------------------------------------------------------------------

class TestTrueupSkipsUnmappedSite:
    """Sites without AE mapping must be SKIPPED, never fabricated."""

    def test_no_ae_credentials_skips_all(self, capsys):
        """Without AE credentials for the broker, fetch_and_trueup returns
        empty and logs SKIPPED (the old no-PT_TOKEN behavior)."""
        with patch.object(fmr, "_can_reach_ae", return_value=False):
            results = fmr.fetch_and_trueup(2026, 5, dry_run=True)

        assert results == []
        captured = capsys.readouterr()
        assert "SKIPPED" in captured.out

    def test_site_without_ae_mapping_is_skipped(self, capsys):
        """A site in site_registry but NOT in inverter_registry -> SKIPPED."""
        # Insert a synthetic site with no AE mapping
        with get_connection("om") as conn:
            conn.execute(
                "INSERT INTO site_registry (site_id, project_co) VALUES (9999, %s) ON CONFLICT DO NOTHING",
                (_SENTINEL,),
            )

        class _NoCallDriver:
            def get_meter_energy(self, *a, **kw):
                raise AssertionError("driver must not be called for unmapped site")

            def close(self):
                """Mirrors AlsoEnergyDriver's real surface.

                Omitting it made this test fail with AttributeError the moment
                fetch_and_trueup started closing the driver (2026-08-17) — a
                fake written to match the code of the day rather than the
                class it stands in for. Same lesson as the Graph fakes, which
                hid four defects for months by only proving the code matched
                itself.
                """

        with patch.object(fmr, "_can_reach_ae", return_value=True):
            with patch.object(fmr, "_get_driver", return_value=_NoCallDriver()):
                with patch.object(fmr, "_ae_bindings", return_value=[]):
                    results = fmr.fetch_and_trueup(2026, 5, dry_run=True)

        captured = capsys.readouterr()
        assert "SKIPPED" in captured.out
        assert not any(r.get("project_co") == _SENTINEL for r in results)

        # Cleanup
        with get_connection("om") as conn:
            conn.execute("DELETE FROM site_registry WHERE project_co = %s", (_SENTINEL,))


# ---------------------------------------------------------------------------
# test_invoice_crosscheck_rollup
# ---------------------------------------------------------------------------

class TestInvoiceCrosscheckRollup:
    """Seeded meter rows vs seeded invoices → correct cross-check."""

    @pytest.fixture(autouse=True)
    def _setup_teardown(self):
        _TEST_SITE_ID = 9999  # Synthetic — never conflicts with real data

        # Ensure synthetic site exists (FK target for meter_trueup.site_id)
        with get_connection("om") as conn:
            conn.execute(
                "INSERT INTO site_registry (site_id, project_co) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (_TEST_SITE_ID, _SENTINEL),
            )
            conn.execute("DELETE FROM meter_trueup WHERE project_co = %s", (_SENTINEL,))
            conn.execute(
                """INSERT INTO meter_trueup
                   (project_co, site_id, period_year, period_month,
                    logger_kwh, meter_kwh, variance_kwh, variance_pct)
                   VALUES (%s, %s, 2026, 5, 10000, 10100, 100, 1.0)
                   ON CONFLICT (site_id, period_year, period_month) DO UPDATE SET
                     meter_kwh = EXCLUDED.meter_kwh""",
                (_SENTINEL, _TEST_SITE_ID),
            )

        # Seed ppa_invoice row — customer, pdf_path, scanned_at are NOT NULL
        with get_connection("ar") as conn:
            conn.execute("DELETE FROM ppa_invoices WHERE project_co = %s", (_SENTINEL,))
            conn.execute(
                """INSERT INTO ppa_invoices
                   (project_co, customer, invoice_year, invoice_month, kwh_usage,
                    total_amount, pdf_path, scanned_at)
                   VALUES (%s, 'Test Customer', 2026, 5, 10150, 507.50,
                           '/tmp/__SMOKE__test.pdf', '2026-06-01')""",
                (_SENTINEL,),
            )

        yield

        # Cleanup
        with get_connection("om") as conn:
            conn.execute("DELETE FROM meter_trueup WHERE project_co = %s", (_SENTINEL,))
            conn.execute("DELETE FROM site_registry WHERE site_id = %s", (_TEST_SITE_ID,))
        with get_connection("ar") as conn:
            conn.execute("DELETE FROM ppa_invoices WHERE project_co = %s", (_SENTINEL,))

    def test_crosscheck_finds_match(self):
        """Meter=10100, Invoice=10150 → diff≈0.5% → MATCH status."""
        results = invoice_crosscheck(2026, 5, [_SENTINEL])
        assert len(results) == 1
        r = results[0]
        assert r["project_co"] == _SENTINEL
        assert r["meter_kwh"] == 10100.0
        assert r["invoice_kwh"] == 10150.0
        assert r["diff_pct"] is not None
        assert abs(r["diff_pct"] - 0.50) < 0.1  # ~0.5%
        assert r["status"] == "MATCH"  # within 2%

    def test_crosscheck_no_invoice_data(self):
        """LLC with no invoice → NO_DATA status."""
        results = invoice_crosscheck(2026, 5, ["NonExistent_LLC"])
        assert len(results) == 1
        assert results[0]["status"] == "NO_DATA"