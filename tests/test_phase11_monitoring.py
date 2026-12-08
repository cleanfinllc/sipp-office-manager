"""
Phase 11 — Monitoring Intelligence Wiring tests.

Tests A1 (OEM adapter), A2 (KPI populator), A3 (correlation filter),
dashboard API endpoints, and scheduler wiring — all against real Postgres.
"""
import importlib.util
import json
import os
import sys
import pytest
from datetime import date

# Ensure project root is on path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.connection import get_connection


def _load_kpi_populator():
    """Import scripts/populate_performance_kpi.py without putting scripts/ on sys.path."""
    path = os.path.join(os.path.dirname(__file__), "..", "scripts",
                        "populate_performance_kpi.py")
    spec = importlib.util.spec_from_file_location("_kpi_populator_phase11", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── A2: KPI Populator ────────────────────────────────────────────────────────

class TestKPIPopulator:
    """Test A2 — scripts/populate_performance_kpi.py (the only writer of
    performance_kpi_daily). Value assertions live in tests/test_kpi_populator.py,
    which seeds a synthetic site; this file covers the schema and the smoke path.

    These used to call core/monitoring/kpi_populator.py, a duplicate whose
    queries referenced columns cf_daily_summary does not have. It raised on
    every call, a blanket except swallowed the error, and both tests passed
    against the resulting empty list. That module is gone.
    """

    def test_kpi_populator_dry_run(self):
        """A dry run on a date with no CF data returns [] — and, crucially, does
        not raise. Every column reference in the query is exercised on the way,
        so a schema drift like the deleted module's fails here instead of
        silently producing zero rows in production."""
        kpi = _load_kpi_populator()
        results = kpi.populate_daily(date(2019, 1, 1), dry_run=True)
        assert results == []

    def test_kpi_columns_present(self):
        """Verify performance_kpi_daily has required columns."""
        conn = get_connection("om")
        try:
            cols = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'performance_kpi_daily'"
            ).fetchall()
            col_names = {c["column_name"] for c in cols}
            for required in ["site_id", "report_date", "actual_kwh", "expected_kwh",
                             "performance_ratio", "availability_pct", "yield_gap_kwh",
                             "yield_gap_usd"]:
                assert required in col_names, f"Missing column: {required}"
        finally:
            conn.close()


# ── A3: Correlation Filter ──────────────────────────────────────────────────

class TestCorrelationFilter:
    """Test A3 — classify_site_drop."""

    def test_classify_weather_transient(self):
        from core.monitoring.correlation import classify_site_drop
        result = classify_site_drop("Test Site", date.today(), 10, 10, -45.0)
        assert result["classification"] == "weather_transient"
        assert result["suppressed"] is True
        assert result["confidence"] > 0.8

    def test_classify_curtailment(self):
        from core.monitoring.correlation import classify_site_drop
        result = classify_site_drop("Test Site", date.today(), 6, 8, -20.0)
        assert result["classification"] == "curtailment"
        assert result["suppressed"] is True

    def test_classify_genuine_fault(self):
        from core.monitoring.correlation import classify_site_drop
        result = classify_site_drop("Test Site", date.today(), 1, 10, -50.0)
        assert result["classification"] == "genuine_fault"
        assert result["suppressed"] is False

    def test_classify_zero_inverters(self):
        from core.monitoring.correlation import classify_site_drop
        result = classify_site_drop("Empty", date.today(), 0, 0, 0.0)
        assert result["classification"] == "unknown"

    def test_alert_correlation_log_columns(self):
        conn = get_connection("om")
        try:
            cols = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'alert_correlation_log'"
            ).fetchall()
            col_names = {c["column_name"] for c in cols}
            for req in ["ae_site_name", "report_date", "classification",
                        "confidence", "suppressed", "basis"]:
                assert req in col_names, f"Missing column: {req}"
        finally:
            conn.close()


# ── A1: OEM Adapter Ingestion ──────────────────────────────────────────────

class TestOEMAdapter:
    """Test A1 — OEM adapter graceful skip."""

    def test_oem_ingest_graceful_skip(self):
        """Script should exit 0 when no credentials configured."""
        import subprocess
        result = subprocess.run(
            [sys.executable, "modules/om-manager/scripts/oem_adapter_ingest.py"],
            capture_output=True, text=True, timeout=30,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
        )
        assert result.returncode == 0
        combined = (result.stdout + result.stderr).lower()
        assert "skip" in combined or "not configured" in combined or "no credentials" in combined


# ── Dashboard API Endpoints ──────────────────────────────────────────────

class TestDashboardAPI:
    """Test Phase 11 dashboard API endpoints."""

    @pytest.fixture
    def client(self):
        os.environ.setdefault("DASHBOARD_API_KEY", "test-key-for-p11")
        from dashboard.app import app
        app.config["TESTING"] = True
        with app.test_client() as client:
            yield client

    @pytest.fixture
    def auth_headers(self, client):
        """Send the key the app actually validates against, not the env var.

        `dashboard.app` reads DASHBOARD_API_KEY once at import and, when it is
        unset, falls back to a random per-process key without writing it back to
        the environment. Any earlier test in the run that imports a dashboard
        module (directly or via a blueprint) triggers that fallback, so the
        `client` fixture's setdefault lands too late and every request here 401s
        — these three tests passed alone and failed in a whole-suite run.
        """
        from dashboard.app import DASHBOARD_API_KEY
        return {"X-API-Key": DASHBOARD_API_KEY}

    def test_monitoring_kpi_endpoint(self, client, auth_headers):
        resp = client.get("/api/monitoring/kpi", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data, list)

    def test_monitoring_correlation_endpoint(self, client, auth_headers):
        """Correlation data via merged /api/monitoring/correlations?source=alert."""
        resp = client.get("/api/monitoring/correlations?source=alert", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data, list)

    def test_monitoring_kpi_with_site_filter(self, client, auth_headers):
        resp = client.get("/api/monitoring/kpi?site_id=1", headers=auth_headers)
        assert resp.status_code == 200


# ── Scheduler Wiring ────────────────────────────────────────────────────

class TestSchedulerWiring:
    """Test that monitoring jobs are registered (config agents + scheduler-internal)."""

    def test_scheduler_has_monitoring_internal_jobs(self):
        """KPI compute and OEM sync are scheduler-internal jobs
        (warehouse-builder pattern), not config agents."""
        with open("scheduler.py") as f:
            source = f.read()
        # KPI job calls scripts/populate_performance_kpi.py via make_kpi_job
        assert "make_kpi_job" in source, "make_kpi_job not in scheduler.py"
        assert "kpi_compute" in source, "kpi_compute job not registered in scheduler.py"
        # OEM sync job calls oem_adapter_ingest.py via make_oem_sync_job
        assert "make_oem_sync_job" in source, "make_oem_sync_job not in scheduler.py"
        assert "oem_adapter_ingest" in source, "OEM adapter script not referenced in scheduler.py"

    def test_scheduler_boot_count(self):
        """Verify scheduler registers expected number of config-based jobs."""
        with open("config/office-config.json") as f:
            cfg = json.load(f)
        agents = cfg.get("agents", {})
        scheduled = {k: v for k, v in agents.items() if v.get("schedule")}
        # 19 config agents have schedules; kpi_populator/oem_ingestion are
        # scheduler-internal jobs (not in config).
        assert len(scheduled) >= 19, f"Expected >=19 scheduled agents, got {len(scheduled)}"


# ── Triage Integration ─────────────────────────────────────────────────

class TestTriageCorrelationIntegration:
    """Test that correlation check is wired into triage."""

    def test_triage_has_correlation_check(self):
        with open("modules/om-manager/scripts/2-triage.py") as f:
            source = f.read()
        assert "def run_correlation_check(" in source
        assert "correlation" in source
