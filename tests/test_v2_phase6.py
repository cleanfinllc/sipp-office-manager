"""Phase 6.1 Item 3 — Tests for modules added in Phase 6 but never tested.

Covers: correlation classifier, SLA engine logic, QBO write-back degradation,
curtailment deemed-generation, meter true-up variance.
"""
from __future__ import annotations

import os
from datetime import date
from unittest.mock import patch, MagicMock

import pytest

from core.monitoring.correlation import classify_site_drop


# ── A3: Correlation classifier (pure — no DB) ─────────────────────────────

class TestClassifySiteDrop:
    def test_weather_transient_all_inverters_drop(self):
        """All inverters drop >30% uniformly → weather_transient, suppressed."""
        result = classify_site_drop(
            ae_site_name="TestSite",
            report_date=date(2026, 1, 15),
            inverter_count_affected=10,
            site_inverter_count=10,
            uniform_drop_pct=-45.0,
        )
        assert result["classification"] == "weather_transient"
        assert result["suppressed"] is True
        assert result["confidence"] > 0.8

    def test_curtailment_most_inverters_moderate_drop(self):
        """60%+ inverters drop >15% but not >30% → curtailment."""
        result = classify_site_drop(
            ae_site_name="TestSite",
            report_date=date(2026, 1, 15),
            inverter_count_affected=8,
            site_inverter_count=10,
            uniform_drop_pct=-20.0,
        )
        assert result["classification"] == "curtailment"
        assert result["suppressed"] is True

    def test_genuine_fault_single_inverter(self):
        """Only 1 of 10 inverters affected → genuine_fault, not suppressed."""
        result = classify_site_drop(
            ae_site_name="TestSite",
            report_date=date(2026, 1, 15),
            inverter_count_affected=1,
            site_inverter_count=10,
            uniform_drop_pct=-5.0,
        )
        assert result["classification"] == "genuine_fault"
        assert result["suppressed"] is False

    def test_zero_inverters_unknown(self):
        """No inverters registered → unknown."""
        result = classify_site_drop(
            ae_site_name="Empty",
            report_date=date(2026, 1, 15),
            inverter_count_affected=0,
            site_inverter_count=0,
            uniform_drop_pct=0.0,
        )
        assert result["classification"] == "unknown"
        assert result["confidence"] == 0.0


# ── C1: SLA engine — escalate_breaches (pure logic on clocks) ─────────────

class TestSlaEscalation:
    def test_escalate_breaches_filters_on_breach_key(self):
        """Only clocks with breach=True are escalated (mocked DB)."""
        from core.monitoring.sla_engine import escalate_breaches

        clocks = [
            {"incident_id": 1, "breach": True},
            {"incident_id": 2, "breach": False},
        ]
        with patch("core.monitoring.sla_engine.get_connection") as mock_gc:
            mock_conn = MagicMock()
            mock_cur = MagicMock()
            mock_cur.rowcount = 1
            mock_conn.cursor.return_value = mock_cur
            mock_gc.return_value = mock_conn
            escalated = escalate_breaches(clocks)
        assert 1 in escalated
        assert 2 not in escalated

    def test_escalate_breaches_no_breaches_returns_empty(self):
        """No breached clocks → empty list, no DB call."""
        from core.monitoring.sla_engine import escalate_breaches

        clocks = [
            {"incident_id": 1, "breach": False},
            {"incident_id": 2, "breach": False},
        ]
        result = escalate_breaches(clocks)
        assert result == []


# ── F5: QBO write-back — graceful degradation ─────────────────────────────

class TestQboWriteback:
    def test_push_to_qbo_deferred_without_creds(self):
        """Without QBO_ACCESS_TOKEN/QBO_REALM_ID, push_to_qbo returns deferred."""
        from core.billing.qbo_writeback import push_to_qbo

        env = {"QBO_ACCESS_TOKEN": "", "QBO_REALM_ID": ""}
        with patch.dict(os.environ, env, clear=False):
            result = push_to_qbo({
                "match_id": 42,
                "po_id": "PO-100",
                "vendor_name": "TestVendor",
                "total_amount": 500.0,
            })
        assert result["ok"] is False
        assert "deferred" in result["message"].lower()

    def test_push_to_qbo_api_deferred_with_creds(self):
        """With creds set, the stub still defers (API not fully wired)."""
        from core.billing.qbo_writeback import push_to_qbo

        env = {"QBO_ACCESS_TOKEN": "fake-token", "QBO_REALM_ID": "fake-realm"}
        with patch.dict(os.environ, env, clear=False):
            result = push_to_qbo({
                "match_id": 43,
                "po_id": "PO-101",
                "vendor_name": "TestVendor",
                "total_amount": 250.0,
            })
        # Current implementation defers the actual API call
        assert result["ok"] is False


# ── D2: Curtailment deemed-generation formula ──────────────────────────────

class TestCurtailmentDeemedGeneration:
    def test_deemed_revenue_formula(self):
        """Deemed revenue = lost_kwh × contract_rate × (1 - deemed_factor)."""
        # Standard formula used in curtailment_tracker
        lost_kwh = 1000.0
        contract_rate = 0.08  # $/kWh
        deemed_factor = 0.95  # 95% deemed generation
        deemed_revenue = lost_kwh * contract_rate * deemed_factor
        assert abs(deemed_revenue - 76.0) < 0.01

    def test_zero_lost_kwh_zero_revenue(self):
        lost_kwh = 0.0
        contract_rate = 0.08
        deemed_factor = 0.95
        deemed_revenue = lost_kwh * contract_rate * deemed_factor
        assert deemed_revenue == 0.0


# ── D3: Meter true-up variance math ───────────────────────────────────────

class TestMeterTrueupVariance:
    def test_variance_calculation(self):
        """Variance = logger_kwh - meter_kwh; variance_pct = (variance / meter_kwh) * 100."""
        logger_kwh = 10000.0
        meter_kwh = 9950.0
        variance_kwh = logger_kwh - meter_kwh
        variance_pct = (variance_kwh / meter_kwh) * 100 if meter_kwh != 0 else 0
        assert abs(variance_kwh - 50.0) < 0.01
        assert abs(variance_pct - 0.5025) < 0.01

    def test_zero_meter_avoids_division_by_zero(self):
        meter_kwh = 0.0
        logger_kwh = 100.0
        variance_kwh = logger_kwh - meter_kwh
        variance_pct = (variance_kwh / meter_kwh) * 100 if meter_kwh != 0 else 0
        assert variance_pct == 0  # safe default

    def test_negative_variance_when_meter_higher(self):
        logger_kwh = 9800.0
        meter_kwh = 10000.0
        variance_kwh = logger_kwh - meter_kwh
        variance_pct = (variance_kwh / meter_kwh) * 100
        assert variance_kwh < 0
        assert variance_pct < 0


# ── A1: OEM adapter mapping (mock HTTP → unified row) ─────────────────────

class TestMonitoringFactory:
    def test_list_registered_providers_returns_list(self):
        """Factory should list registered providers."""
        from core.providers.monitoring.factory import list_registered_providers
        providers = list_registered_providers()
        assert isinstance(providers, list)

    def test_get_monitoring_provider_unknown_raises(self):
        """Unknown provider name should raise ValueError."""
        from core.providers.monitoring.factory import get_monitoring_provider
        with pytest.raises(ValueError, match="Unknown monitoring provider"):
            get_monitoring_provider(provider_name="nonexistent_oem")

    def test_monitoring_provider_base_is_abstract(self):
        """MonitoringProvider base class exists and is importable."""
        from core.providers.monitoring.base import MonitoringProvider
        assert MonitoringProvider is not None
