"""
SOC 2 Type 2 — CC9: Risk Mitigation + Availability

CC9.1  Risks of business disruption are identified and mitigated
CC9.2  Third-party and vendor risks are assessed

Plus:
A1.2   Environmental protections, software, data backup processes in place
A1.3   Recovery plan procedures are in place to restore services
"""
from __future__ import annotations

import pytest
from tests.compliance.framework import (
    ROOT, ComplianceResult, ResultsCollector, Status,
    grep,
)

pytestmark = pytest.mark.compliance

INFRA  = ROOT / "infra" / "gcp" / "__main__.py"
DEPLOY = ROOT / "deploy.py"
REQS   = ROOT / "requirements.txt"


# ── CC9.1 — Business disruption risk mitigation ───────────────────────────────

def test_cc9_1_cloud_sql_deletion_protection(C: ResultsCollector):
    hits = grep(r"deletion_protection.*True|deletion.protection.*true", INFRA) if INFRA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC9.1-A",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="Cloud SQL deletion protection enabled",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=(f"deletion_protection=True in infra/gcp/__main__.py:{hits[0][0]}"
                  if ok else "deletion_protection not found — verify Cloud SQL settings"),
        severity="high",
    ))


def test_cc9_1_db_backup_script_exists(C: ResultsCollector):
    backup = ROOT / "scripts" / "db-backup.py"
    ok = backup.exists()
    C.add(ComplianceResult(
        control_id="CC9.1-B",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="Database backup script (scripts/db-backup.py) exists",
        status=Status.PASS if ok else Status.FAIL,
        evidence="scripts/db-backup.py found" if ok else "No DB backup script found",
        recommendation="Schedule db-backup.py to run nightly via Cloud Scheduler",
        severity="high",
    ))
    assert ok


def test_cc9_1_db_restore_script_exists(C: ResultsCollector):
    restore = ROOT / "scripts" / "db-restore.py"
    ok = restore.exists()
    C.add(ComplianceResult(
        control_id="CC9.1-C",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="Database restore script (scripts/db-restore.py) exists",
        status=Status.PASS if ok else Status.FAIL,
        evidence="scripts/db-restore.py found" if ok else "No DB restore script found",
        severity="high",
    ))
    assert ok


def test_cc9_1_health_endpoint_available(C: ResultsCollector):
    app = ROOT / "dashboard" / "app.py"
    hits = grep(r'"/health"|health.*endpoint|def health', app)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC9.1-D",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="/health endpoint exists for load balancer health checks",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"health endpoint at app.py:{hits[0][0]}" if ok
                 else "No /health endpoint found",
        severity="medium",
    ))
    assert ok


def test_cc9_1_scheduler_for_critical_agents(C: ResultsCollector):
    scheduler = ROOT / "scheduler.py"
    ok = scheduler.exists()
    C.add(ComplianceResult(
        control_id="CC9.1-E",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="Scheduler (scheduler.py) ensures critical agent runs are automated",
        status=Status.PASS if ok else Status.FAIL,
        evidence="scheduler.py found — automated agent scheduling in place"
                 if ok else "scheduler.py not found",
        severity="medium",
    ))
    assert ok


# ── CC9.2 — Vendor / third-party risk ────────────────────────────────────────

def test_cc9_2_secret_manager_for_third_party_creds(C: ResultsCollector):
    hits = grep(r"secret.manager|SecretManager|secret_manager", DEPLOY) if DEPLOY.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC9.2-A",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="Third-party API credentials stored in GCP Secret Manager (not source code)",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Secret Manager referenced in deploy.py:{hits[0][0]}" if ok
                 else "Secret Manager not found in deploy.py",
        severity="critical",
    ))
    assert ok


def test_cc9_2_oauth_domain_restriction(C: ResultsCollector):
    auth = ROOT / "core" / "auth.py"
    hits = grep(r"OAUTH_ALLOWED_DOMAIN|allowed_domain|oauth.*domain", auth) if auth.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC9.2-B",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="OAuth login restricted to approved domain (OAUTH_ALLOWED_DOMAIN)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=(f"Domain restriction at auth.py:{hits[0][0]}"
                  if ok else "No OAuth domain restriction found"),
        recommendation="Set OAUTH_ALLOWED_DOMAIN to restrict Google login to your org domain",
        severity="high",
    ))
    assert ok


def test_cc9_2_infra_check_agent_exists(C: ResultsCollector):
    infra_check = ROOT / "agents" / "infra_check.py"
    ok = infra_check.exists()
    C.add(ComplianceResult(
        control_id="CC9.2-C",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="infra_check agent validates external API credentials daily",
        status=Status.PASS if ok else Status.FAIL,
        evidence="agents/infra_check.py exists — daily credential health checks"
                 if ok else "infra_check.py not found",
        severity="medium",
    ))
    assert ok


# ── A1.2 / A1.3 — Availability and recovery ──────────────────────────────────

def test_a1_2_cloud_run_auto_scaling(C: ResultsCollector):
    hits = grep(r"min_instance.*count|max_instance.*count|autoscaling|auto.scal", INFRA) if INFRA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A1.2-A",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="Cloud Run auto-scaling configured for availability",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=(f"Auto-scaling config in infra/gcp/__main__.py:{hits[0][0]}"
                  if ok else "Auto-scaling not detected — verify Cloud Run settings"),
        severity="medium",
    ))


def test_a1_3_warehouse_rebuild_scheduled(C: ResultsCollector):
    scheduler = ROOT / "scheduler.py"
    hits = grep(r"warehouse|rebuild|7.*am|07:00", scheduler) if scheduler.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A1.3-A",
        framework="SOC2",
        category="CC9 — Risk Mitigation",
        title="Warehouse rebuild scheduled (daily at 7 AM) for data availability",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=(f"Warehouse rebuild schedule found in scheduler.py:{hits[0][0]}"
                  if ok else "Warehouse rebuild schedule not found in scheduler.py"),
        severity="low",
    ))
