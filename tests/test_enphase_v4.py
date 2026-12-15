"""Tests for Enphase Enlighten API v4 adapter (Phase 13).

Named accept tests (R4):
- test_enphase_v4_token_refresh: canned token response + rotation persisted to tmp_path overlay
- test_enphase_v4_production_parsing: canned /energy_lifetime → normalized daily kWh rows
- test_enphase_no_credentials_skips: no env vars → graceful skip, no HTTP attempted
"""
import json
import os
import time
from datetime import date, datetime
from unittest.mock import patch, MagicMock

import pytest

from core.providers.monitoring import local_overlay as token_store


@pytest.fixture(autouse=True)
def isolated_token_store(tmp_path, monkeypatch):
    """Point the seed and the writable token store at temp files.

    Mandatory, not hygiene: without it every test here reads the real Enphase
    credential (so a clear-env test still sees a token) and the refresh test
    writes its fake rotated token into credentials/monitoring-tokens.json,
    breaking live Enphase auth until the token is re-minted.

    DEFAULT_STORE is patched as well as the env var, because the no-credentials
    tests run under ``patch.dict(os.environ, {}, clear=True)`` — that wipes
    MONITORING_TOKEN_STORE and store_path() falls back to the real file.
    """
    monkeypatch.setattr(token_store, "SEED_FILE", tmp_path / "seed.json")
    monkeypatch.setattr(token_store, "DEFAULT_STORE", tmp_path / "store.json")
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(tmp_path / "store.json"))
    return tmp_path


# ---------------------------------------------------------------------------
# test_enphase_no_credentials_skips
# ---------------------------------------------------------------------------

class TestEnphaseNoCredentials:
    """Graceful skip when no env vars are set (R6 deliverable)."""

    def test_enphase_no_credentials_skips(self):
        """No ENPHASE_API_KEY / ENPHASE_REFRESH_TOKEN → all methods return empty."""
        with patch.dict(os.environ, {}, clear=True):
            # Remove any enphase env vars that might be set
            env_clean = {k: v for k, v in os.environ.items()
                         if not k.startswith("ENPHASE")}
            with patch.dict(os.environ, env_clean, clear=True):
                from core.providers.monitoring.enphase import EnphaseAdapter
                adapter = EnphaseAdapter()

                assert adapter._has_credentials() is False
                assert adapter.list_sites() == []
                assert adapter.get_site_status("123")["status"] == "unknown"
                assert adapter.get_energy_production(
                    "123", date(2026, 6, 1), date(2026, 6, 10)) == []
                assert adapter.get_inverter_data(
                    "123", datetime(2026, 6, 1), datetime(2026, 6, 2)) == []
                assert adapter.get_active_alerts("123") == []


# ---------------------------------------------------------------------------
# test_enphase_v4_token_refresh
# ---------------------------------------------------------------------------

class TestEnphaseTokenRefresh:
    """Token refresh with rotation persisted to local overlay (tmp_path)."""

    def test_enphase_v4_token_refresh(self, isolated_token_store):
        """Canned token response → access_token set, rotated refresh_token persisted."""
        overlay_file = isolated_token_store / "store.json"

        # The canned response from the token endpoint
        token_response = json.dumps({
            "access_token": "new_access_token_12345",
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": "rotated_refresh_token_67890",
        }).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = token_response
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        env = {
            "ENPHASE_API_KEY": "test_api_key",
            "ENPHASE_CLIENT_ID": "test_client_id",
            "ENPHASE_CLIENT_SECRET": "test_client_secret",
            "ENPHASE_REFRESH_TOKEN": "initial_refresh_token",
        }

        with patch.dict(os.environ, env, clear=False):
            from core.providers.monitoring.enphase import EnphaseAdapter
            adapter = EnphaseAdapter()

            with patch("core.providers.monitoring.enphase.urlopen", return_value=mock_resp):
                result = adapter._maybe_refresh()

            assert result is True
            assert adapter._access_token == "new_access_token_12345"
            assert adapter._refresh_token == "rotated_refresh_token_67890"
            assert adapter._token_expiry > time.time()

            # The rotation must reach the writable store — it is the only copy.
            # The env seed is never updated, so a lost write means the next run
            # replays a dead token and 401s.
            assert overlay_file.exists()
            saved = json.loads(overlay_file.read_text())
            assert saved["enphase"]["refresh_token"] == "rotated_refresh_token_67890"
            assert saved["enphase"]["access_token"] == "new_access_token_12345"


# ---------------------------------------------------------------------------
# test_enphase_v4_production_parsing
# ---------------------------------------------------------------------------

class TestEnphaseProductionParsing:
    """Canned /energy_lifetime → normalized daily kWh rows via differencing."""

    def test_enphase_v4_production_parsing(self):
        """Canned energy_lifetime response → correct daily kWh values.

        v4 "production" is a DAILY Wh series (verified live against system
        500070 on 2026-06-12) — NOT cumulative. 10000 Wh/day → 10.0 kWh/day.
        """
        energy_lifetime_response = {
            "system_id": 12345,
            "start_date": "2026-06-01",
            "end_date": "2026-06-05",
            "production": [10000, 13000, 15000, 12000, 15000],
        }

        mock_api_get = MagicMock(return_value=energy_lifetime_response)

        env = {
            "ENPHASE_API_KEY": "test_api_key",
            "ENPHASE_REFRESH_TOKEN": "test_refresh_token",
            "ENPHASE_CLIENT_ID": "test_client_id",
        }

        with patch.dict(os.environ, env, clear=False):
            from core.providers.monitoring.enphase import EnphaseAdapter
            adapter = EnphaseAdapter()
            # Set a valid access token so _maybe_refresh doesn't try network
            adapter._access_token = "valid_token"
            adapter._token_expiry = time.time() + 3600

            with patch.object(adapter, "_api_get", mock_api_get):
                rows = adapter.get_energy_production(
                    "12345",
                    date(2026, 6, 1),
                    date(2026, 6, 5),
                )

        assert len(rows) == 5
        # Day 1: 10000 Wh = 10.0 kWh (first day, baseline 0)
        assert rows[0]["timestamp"] == "2026-06-01"
        assert rows[0]["energy_kwh"] == 10.0
        # Day 2: 23000 - 10000 = 13000 Wh = 13.0 kWh
        assert rows[1]["timestamp"] == "2026-06-02"
        assert rows[1]["energy_kwh"] == 13.0
        # Day 3: 38000 - 23000 = 15000 Wh = 15.0 kWh
        assert rows[2]["energy_kwh"] == 15.0
        # Day 4: 50000 - 38000 = 12000 Wh = 12.0 kWh
        assert rows[3]["energy_kwh"] == 12.0
        # Day 5: 65000 - 50000 = 15000 Wh = 15.0 kWh
        assert rows[4]["energy_kwh"] == 15.0
        # peak_power_kw and irradiance_wh_m2 should be None
        assert rows[0]["peak_power_kw"] is None
        assert rows[0]["irradiance_wh_m2"] is None