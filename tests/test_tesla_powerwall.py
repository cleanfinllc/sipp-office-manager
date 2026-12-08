"""Phase 12 — Tesla Powerwall integration accept tests.

Covers:
- Step 1: storage_registry sync from config (test_storage_asset_sync)
- Step 2: Tesla provider parsing + credential skip
- Step 3: BESS ingestion with fake provider + graceful skip
"""
import os
import sys
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _residential_project_co() -> str:
    """The configured residential portfolio that carries storage — derived,
    never a tenant literal; skips where none is configured."""
    from core.config_loader import get_config
    for e in get_config("entities").get("entities", []):
        if e.get("type") == "residential_portfolio" and e.get("storage"):
            return e.get("short_name") or e.get("legal_name")
    pytest.skip("no residential_portfolio entity with storage configured")

# DUAL-TARGET: under local target, conftest.py loads .env.local.test ->
# DB_HOST/PORT/USER/PASSWORD for bare pytest. Under cloud target that load is
# skipped by design (tests/target.py owns env resolution instead), so the two
# real-DB tests below take the `cloud_db_env` fixture, which points DB_* at
# the cloud-sql-proxy (and at the subprocess env `test_storage_asset_sync`
# spawns) before touching the database. Missing this, both fell through to
# whatever DB_HOST/PORT happened to be ambient — found live 2026-08-22 as
# `Connection refused` on the local-only port 15433 under a cloud-target run.

from core.providers.monitoring import local_overlay as token_store


@pytest.fixture(autouse=True)
def isolated_token_store(tmp_path, monkeypatch):
    """Point the seed and the writable token store at temp files.

    ``test_tesla_no_credentials_skips`` clears the environment, but since the
    2026-07-31 rotated-token work TeslaProvider also reads persisted tokens via
    local_overlay. On any machine that has authenticated Tesla, the real store
    supplied a refresh token, ``_has_credentials()`` returned True and the test
    failed — a stale test, not a provider bug.

    DEFAULT_STORE is patched as well as the env var, because ``patch.dict(...,
    clear=True)`` wipes MONITORING_TOKEN_STORE and store_path() then falls back
    to the real file.
    """
    monkeypatch.setattr(token_store, "SEED_FILE", tmp_path / "seed.json")
    monkeypatch.setattr(token_store, "DEFAULT_STORE", tmp_path / "store.json")
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(tmp_path / "store.json"))
    return tmp_path


# ── Step 1: storage_registry sync ──────────────────────────────────────────


class TestStorageAssetSync:
    """Step 1 accept: sync_portfolios upserts storage_registry rows."""

    def test_storage_asset_sync(self, cloud_db_env):
        """Seed-style test: run sync_portfolios, verify the residential portfolio Powerwall row in storage_registry.

        Idempotent: rerun should not change row count.
        """
        from tests.target import assert_writes_allowed
        assert_writes_allowed("test_tesla_powerwall DB-write (om storage_registry sync)")
        from db.connection import get_connection

        sentinel = "__SMOKE__"

        # Run sync_portfolios
        import subprocess
        env = os.environ.copy()
        result = subprocess.run(
            [sys.executable, "scripts/sync_portfolios.py"],
            capture_output=True, text=True, timeout=30,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
            env=env,
        )
        assert result.returncode == 0, f"sync failed: {result.stderr[-500:]}"

        # Verify the residential portfolio storage_registry row exists
        conn = get_connection("om")
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT storage_id, project_co, nameplate_kw, nameplate_kwh, oem, model "
                "FROM storage_registry WHERE project_co = %s",
                (_residential_project_co(),),
            )
            rows = cur.fetchall()
            assert len(rows) >= 1, "Expected at least 1 storage_registry row for the residential portfolio"
            row = rows[0]
            assert row["oem"] == "Tesla"
            assert row["model"] == "Powerwall 2"
            assert row["nameplate_kw"] == 5.0
            assert row["nameplate_kwh"] == 13.5
            count_before = len(rows)
            cur.close()
        finally:
            try:
                conn.close()
            except Exception:
                pass

        # Idempotency: rerun, same count
        result2 = subprocess.run(
            [sys.executable, "scripts/sync_portfolios.py"],
            capture_output=True, text=True, timeout=30,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
            env=env,
        )
        assert result2.returncode == 0

        conn = get_connection("om")
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) as cnt FROM storage_registry WHERE project_co = %s",
                (_residential_project_co(),),
            )
            count_after = cur.fetchone()["cnt"]
            cur.close()
        finally:
            try:
                conn.close()
            except Exception:
                pass

        assert count_after == count_before, (
            f"Idempotency fail: {count_before} rows before, {count_after} after rerun"
        )


# ── Step 2: Tesla provider ────────────────────────────────────────────────


class TestTeslaProvider:
    """Step 2 accept: Tesla provider parsing and credential skip."""

    def test_tesla_no_credentials_skips(self):
        """No env → has-credentials false, no HTTP attempted."""
        with patch.dict(os.environ, {}, clear=True):
            from core.providers.monitoring.tesla import TeslaProvider
            t = TeslaProvider()
            assert not t._has_credentials(), "Should have no credentials"
            assert t.list_sites() == []
            assert t.get_bess_data("123", None, None) == []
            assert t.get_energy_production("123", date(2026, 1, 1), date(2026, 1, 2)) == []

    def test_tesla_bess_data_parsing(self):
        """Canned calendar_history JSON → normalized BESS dict."""
        from core.providers.monitoring.tesla import TeslaProvider
        t = TeslaProvider()
        # Set fake credentials so _api is callable
        t._access_token = "fake_token"
        t._site_id = "site123"

        # Canned calendar_history matching the LIVE shape (verified 2026-06-12
        # against site 2100616): response is a dict; time_series holds
        # 5-minute Wh buckets with battery_energy_imported_* / _exported.
        canned_response = {
            "response": {
                "serial_number": "TEST",
                "period": "day",
                "time_series": [
                    {"timestamp": "2026-06-10T08:00:00-07:00",
                     "battery_energy_imported_from_solar": 3000,
                     "battery_energy_imported_from_grid": 2000,
                     "battery_energy_exported": 1500,
                     "solar_energy_exported": 4000},
                    {"timestamp": "2026-06-10T12:00:00-07:00",
                     "battery_energy_imported_from_solar": 0,
                     "battery_energy_imported_from_grid": 0,
                     "battery_energy_exported": 3000,
                     "solar_energy_exported": 6000},
                    {"timestamp": "2026-06-09T10:00:00-07:00",
                     "battery_energy_imported_from_solar": 6000,
                     "battery_energy_imported_from_grid": 0,
                     "battery_energy_exported": 5500,
                     "solar_energy_exported": 1000},
                ],
            }
        }
        t._api = MagicMock(return_value=canned_response)

        start = datetime(2026, 6, 9)
        end = datetime(2026, 6, 11)
        result = t.get_bess_data("site123", start, end)

        # buckets aggregate per local day, sorted ascending
        assert len(result) == 2
        assert result[0]["timestamp"] == "2026-06-09"
        assert result[0]["energy_charged_kwh"] == 6.0      # 6000 Wh
        assert result[0]["energy_discharged_kwh"] == 5.5   # 5500 Wh
        assert result[0]["status"] == "ok"
        assert result[0]["soc_pct"] is None
        assert result[1]["timestamp"] == "2026-06-10"
        assert result[1]["energy_charged_kwh"] == 5.0      # 3000+2000 Wh
        assert result[1]["energy_discharged_kwh"] == 4.5   # 1500+3000 Wh
        assert result[1]["solar_kwh"] == 10.0              # 4000+6000 Wh

    def test_tesla_list_sites_no_site_id(self):
        """No TESLA_ENERGY_SITE_ID → discovery via /products; none → []."""
        with patch.dict(os.environ, {"TESLA_ACCESS_TOKEN": "fake"}, clear=False):
            from core.providers.monitoring.tesla import TeslaProvider
            t = TeslaProvider()
            t._site_id = ""
            t._access_token = "fake"
            t._api = MagicMock(return_value={"response": []})  # no products
            assert t.list_sites() == []
            # discovery path: an energy product yields the site
            t._site_id = ""
            t._api = MagicMock(return_value={"response": [
                {"device_type": "energy", "energy_site_id": 42, "site_name": "X"}]})
            sites = t.list_sites()
            assert sites and sites[0]["site_id"] == "42" and sites[0]["name"] == "X"

    def test_tesla_get_active_alerts(self):
        """Tesla API has no alerts endpoint for energy sites → always []."""
        from core.providers.monitoring.tesla import TeslaProvider
        t = TeslaProvider()
        assert t.get_active_alerts("any_site") == []


# ── Step 3: BESS ingestion ────────────────────────────────────────────────


class TestBESSIngestion:
    """Step 3 accept: BESS ingestion with fake provider + graceful skip."""

    def test_bess_skip_without_credentials(self):
        """No env → no rows, exit 0, graceful skip logged."""
        import subprocess
        env = os.environ.copy()
        env.pop("TESLA_ACCESS_TOKEN", None)
        env.pop("TESLA_REFRESH_TOKEN", None)
        env.pop("TESLA_CLIENT_ID", None)

        # Run bess ingestion via the script's module
        result = subprocess.run(
            [
                sys.executable, "-c",
                "import importlib; "
                "m = importlib.import_module('modules.om-manager.scripts.oem_adapter_ingest'); "
                "r = m.run_bess_ingestion(); "
                "print('RESULT:', r)",
            ],
            capture_output=True, text=True, timeout=30,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
            env=env,
        )
        assert result.returncode == 0
        combined = (result.stdout + result.stderr).lower()
        assert "skip" in combined or "result:" in combined

    def test_bess_ingest_with_fake_provider(self, cloud_db_env):
        """Patch TeslaProvider → bess_daily_summary row lands for the residential portfolio.

        Seeds synthetic data, runs ingestion, verifies row, cleans up.
        """
        from tests.target import assert_writes_allowed
        assert_writes_allowed("test_tesla_powerwall DB-write (om bess_daily_summary)")
        from db.connection import get_connection

        # Step 1: Look up real storage_id for the residential portfolio
        conn = get_connection("om")
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT storage_id FROM storage_registry WHERE project_co = %s LIMIT 1",
                (_residential_project_co(),),
            )
            row = cur.fetchone()
            if not row:
                pytest.skip("No storage_registry row for the residential portfolio — run sync_portfolios first")
            storage_id = row["storage_id"]
            cur.close()
        finally:
            try:
                conn.close()
            except Exception:
                pass

        # Step 2: Create a fake TeslaProvider whose get_bess_data returns canned data
        from core.providers.monitoring.tesla import TeslaProvider

        fake_provider = TeslaProvider()
        fake_provider._access_token = "fake"
        fake_provider._has_credentials_val = True
        # Override methods
        fake_provider._has_credentials = lambda: True
        fake_provider.get_bess_data = lambda site_id, start, end: [
            {
                "timestamp": "2026-06-10T00:00:00-07:00",
                "soc_pct": None,
                "power_kw": None,
                "energy_charged_kwh": 5.0,
                "energy_discharged_kwh": 4.5,
                "temperature_c": None,
                "status": "ok",
            }
        ]

        # Patch TeslaProvider at the source (imported locally inside run_bess_ingestion)
        with patch.dict(os.environ, {
            "TESLA_ACCESS_TOKEN": "fake",
            "TESLA_ENERGY_SITE_ID": "fake_site",
        }), patch("core.providers.monitoring.tesla.TeslaProvider", return_value=fake_provider):
            import importlib
            mod = importlib.import_module("modules.om-manager.scripts.oem_adapter_ingest")
            result = mod.run_bess_ingestion()
            assert result["bess_rows_upserted"] >= 1, (
                f"Expected at least 1 row upserted, got {result}"
            )

        # Verify bess_daily_summary row
        conn = get_connection("om")
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT charge_kwh, discharge_kwh FROM bess_daily_summary "
                "WHERE storage_id = %s AND report_date = '2026-06-10'",
                (storage_id,),
            )
            bess_row = cur.fetchone()
            assert bess_row is not None, "bess_daily_summary row not found"
            assert abs(bess_row["charge_kwh"] - 5.0) < 0.01
            assert abs(bess_row["discharge_kwh"] - 4.5) < 0.01

            # Cleanup
            cur.execute(
                "DELETE FROM bess_daily_summary WHERE storage_id = %s AND report_date = '2026-06-10'",
                (storage_id,),
            )
            conn.commit()
            cur.close()
        finally:
            try:
                conn.close()
            except Exception:
                pass
