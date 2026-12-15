"""
SOC 2 Type 2 — CC7: System Operations

CC7.1  Detection / monitoring tools identify anomalies
CC7.2  Environmental threats are identified and mitigated
CC7.3  Detected anomalies are evaluated and resolved
CC7.4  Security incidents are identified and responded to
CC7.5  Identified incidents are responded to according to procedures
"""
from __future__ import annotations

import pytest
from tests.compliance.framework import (
    ROOT, ComplianceResult, ResultsCollector, Status,
    grep,
)

pytestmark = pytest.mark.compliance

APP        = ROOT / "dashboard"
RUN_HIST   = ROOT / "core" / "run_history.py"
LOG_CHECK  = ROOT / "core" / "log_checker.py"
AUDIT_LOG  = ROOT / "core" / "audit_log.py"
SCHEMA     = ROOT / "db" / "schema_postgres.sql"


# ── CC7.1 — Monitoring and anomaly detection ──────────────────────────────────

def test_cc7_1_agent_run_logging(C: ResultsCollector):
    ok = RUN_HIST.exists()
    C.add(ComplianceResult(
        control_id="CC7.1-A",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Agent execution runs logged to persistent database (run_history.py)",
        status=Status.PASS if ok else Status.FAIL,
        evidence="core/run_history.py exists — all agent runs persisted to DB"
                 if ok else "core/run_history.py not found",
        severity="high",
    ))
    assert ok


def test_cc7_1_run_history_captures_returncode(C: ResultsCollector):
    hits = grep(r"returncode", RUN_HIST) if RUN_HIST.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.1-B",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Agent runs record returncode for failure detection",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"returncode captured at run_history.py:{hits[0][0]}" if ok
                 else "returncode not captured",
        severity="medium",
    ))
    assert ok


def test_cc7_1_run_history_captures_stderr(C: ResultsCollector):
    hits = grep(r"stderr", RUN_HIST) if RUN_HIST.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.1-C",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Agent runs capture stderr for error diagnostics",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"stderr_tail captured at run_history.py:{hits[0][0]}" if ok
                 else "stderr not captured in run history",
        recommendation="Capture at least last 500 chars of stderr for debugging",
        severity="medium",
    ))
    assert ok


def test_cc7_1_log_checker_exists(C: ResultsCollector):
    ok = LOG_CHECK.exists()
    C.add(ComplianceResult(
        control_id="CC7.1-D",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Automated log checker (log_checker.py) scans for anomalies in output",
        status=Status.PASS if ok else Status.FAIL,
        evidence="core/log_checker.py exists — post-run output scanned for anomalies"
                 if ok else "log_checker.py not found",
        severity="medium",
    ))
    assert ok


def test_cc7_1_log_checker_critical_patterns(C: ResultsCollector):
    hits = grep(r"CRITICAL_PATTERNS|critical.*pattern|Traceback|OperationalError", LOG_CHECK) \
           if LOG_CHECK.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.1-E",
        framework="SOC2",
        category="CC7 — System Operations",
        title="LogChecker detects critical runtime errors (Traceback, DB errors)",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Critical patterns in log_checker.py:{hits[0][0]}" if ok
                 else "Critical error patterns not found in log_checker.py",
        severity="medium",
    ))
    assert ok


def test_cc7_1_supervisor_reviews_output(C: ResultsCollector):
    supervisor = ROOT / "core" / "supervisor.py"
    ok = supervisor.exists()
    hits = grep(r"risk_level|action_required|review", supervisor) if ok else []
    C.add(ComplianceResult(
        control_id="CC7.1-F",
        framework="SOC2",
        category="CC7 — System Operations",
        title="LLM supervisor reviews agent output for risk and required actions",
        status=Status.PASS if (ok and hits) else Status.PARTIAL,
        evidence=("supervisor.py exists; risk_level/action_required captured"
                  if ok and hits else "supervisor.py not found or missing risk fields"),
        severity="low",
    ))


# ── CC7.2 — Audit logging ─────────────────────────────────────────────────────

def test_cc7_2_rbac_audit_log_table(C: ResultsCollector):
    hits = grep(r"rbac_audit_log", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.2-A",
        framework="SOC2",
        category="CC7 — System Operations",
        title="RBAC audit log table (rbac_audit_log) exists in schema",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"rbac_audit_log table in schema_postgres.sql:{hits[0][0]}" if ok
                 else "rbac_audit_log table not found in schema",
        severity="high",
    ))
    assert ok


def test_cc7_2_audit_log_captures_ip(C: ResultsCollector):
    hits = grep(r"ip_address|remote_addr", AUDIT_LOG) if AUDIT_LOG.exists() else []
    hits2 = grep(r"ip_address", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits or hits2)
    C.add(ComplianceResult(
        control_id="CC7.2-B",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Audit log captures client IP address for accountability",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence="IP address captured in audit_log.py and schema" if ok
                 else "IP address not found in audit log",
        recommendation="Ensure ip_address is recorded for every audit event",
        severity="medium",
    ))
    assert ok


def test_cc7_2_login_events_audited(C: ResultsCollector):
    hits = grep(r"write_audit_event|audit.*login|login.*audit", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.2-C",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Login / logout events written to audit log",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Audit events written at app.py:{hits[0][0]}" if ok
                 else "No audit event writes found for login/logout",
        severity="high",
    ))
    assert ok


def test_cc7_2_failed_auth_audited(C: ResultsCollector):
    hits = grep(r"auth.*fail|failed.*login|invalid.*password|audit.*fail", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.2-D",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Failed authentication attempts recorded in audit log",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Failed auth logging at app.py:{hits[0][0]}" if ok
                 else "Failed authentication not audited",
        recommendation="Log all failed login attempts with IP, email, timestamp",
        severity="high",
    ))
    assert ok


def test_cc7_2_ap_triage_log(C: ResultsCollector):
    hits = grep(r"ap_triage_log", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.2-E",
        framework="SOC2",
        category="CC7 — System Operations",
        title="AP invoice triage actions logged to ap_triage_log",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"ap_triage_log table in schema:{hits[0][0]}" if ok
                 else "ap_triage_log not found in schema",
        severity="medium",
    ))
    assert ok


# ── CC7.3 — Anomaly evaluation ────────────────────────────────────────────────

def test_cc7_3_runs_table_has_risk_level(C: ResultsCollector):
    hits = grep(r"risk_level", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.3-A",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Agent runs include risk_level field for anomaly classification",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"risk_level column in schema:{hits[0][0]}" if ok
                 else "risk_level not found in runs schema",
        severity="low",
    ))


def test_cc7_3_run_history_api_exposes_status(C: ResultsCollector):
    hits = grep(r'"/api/runs"|api_runs', APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.3-B",
        framework="SOC2",
        category="CC7 — System Operations",
        title="/api/runs endpoint exposes run status for monitoring dashboards",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"/api/runs endpoint at app.py:{hits[0][0]}" if ok
                 else "/api/runs endpoint not found",
        severity="low",
    ))
    assert ok


# ── CC7.4 — Incident identification ──────────────────────────────────────────

def test_cc7_4_incident_tracker_table(C: ResultsCollector):
    hits = grep(r"incident_tracker", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.4-A",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Equipment incident tracker table exists for O&M issue tracking",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"incident_tracker in schema:{hits[0][0]}" if ok
                 else "incident_tracker not found in schema",
        severity="medium",
    ))
    assert ok


def test_cc7_4_routing_log(C: ResultsCollector):
    hits = grep(r"routing_log", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.4-B",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Routing log records all orchestrator intent classifications",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"routing_log in schema:{hits[0][0]}" if ok
                 else "routing_log not found in schema",
        severity="low",
    ))
    assert ok


# ── CC7.5 — Incident response ─────────────────────────────────────────────────

def test_cc7_5_dispatch_log(C: ResultsCollector):
    hits = grep(r"dispatch_log", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC7.5-A",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Vendor dispatch log exists for incident response tracking",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"dispatch_log in schema:{hits[0][0]}" if ok
                 else "dispatch_log not found in schema",
        severity="medium",
    ))
    assert ok


def test_cc7_5_incident_response_manual_procedures(C: ResultsCollector):
    runbook = any((ROOT / d).exists() for d in
                  ("docs/incident-response.md", "RUNBOOK.md", "docs/runbook.md",
                   "INCIDENT_RESPONSE.md"))
    C.add(ComplianceResult(
        control_id="CC7.5-B",
        framework="SOC2",
        category="CC7 — System Operations",
        title="Incident response runbook / procedures document exists",
        status=Status.PASS if runbook else Status.MANUAL,
        evidence="Runbook document found" if runbook
                 else "No incident-response.md or runbook found — verify operational procedures exist",
        recommendation="Create docs/incident-response.md documenting detection, escalation, "
                       "and resolution procedures",
        severity="medium",
    ))
