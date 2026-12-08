"""
ISO/IEC 27001:2022 — Annex A.16: Information Security Incident Management

A.16.1.1  Responsibilities and procedures
A.16.1.2  Reporting information security events
A.16.1.3  Reporting information security weaknesses
A.16.1.4  Assessment and decisions on information security events
A.16.1.5  Response to information security incidents
A.16.1.6  Learning from information security incidents
A.16.1.7  Collection of evidence
"""
from __future__ import annotations

import pytest
from tests.compliance.framework import (
    ROOT, ComplianceResult, ResultsCollector, Status,
    grep,
)

pytestmark = pytest.mark.compliance

APP    = ROOT / "dashboard"
SCHEMA = ROOT / "db" / "schema_postgres.sql"


# ── A.16.1.1 — Responsibilities and procedures ───────────────────────────────

def test_a16_1_1_incident_tracker_schema(C: ResultsCollector):
    hits = grep(r"incident_tracker", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.1-A",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Incident tracking table (incident_tracker) in database schema",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"incident_tracker table at schema:{hits[0][0]}" if ok
                 else "incident_tracker not in schema",
        severity="high",
    ))
    assert ok


def test_a16_1_1_dispatch_log_for_response(C: ResultsCollector):
    hits = grep(r"dispatch_log", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.1-B",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Dispatch log tracks incident response actions (vendor assignments, email)",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"dispatch_log table at schema:{hits[0][0]}" if ok
                 else "dispatch_log not in schema",
        severity="medium",
    ))
    assert ok


# ── A.16.1.2 — Reporting security events ─────────────────────────────────────

def test_a16_1_2_agent_failures_logged(C: ResultsCollector):
    run_hist = ROOT / "core" / "run_history.py"
    hits = grep(r"status.*failure|failure.*status|returncode.*!=\s*0", run_hist) if run_hist.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.2-A",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Agent execution failures recorded with status=failure in run history",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Failure status at run_history.py:{hits[0][0]}" if ok
                 else "No failure status logging found",
        severity="high",
    ))
    assert ok


def test_a16_1_2_om_alerts_via_ae_api(C: ResultsCollector):
    ae_analyst = ROOT / "core" / "ae_analyst.py"
    ok = ae_analyst.exists()
    C.add(ComplianceResult(
        control_id="A.16.1.2-B",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="O&M incidents surfaced via AlsoEnergy MCP alert queries (ae_analyst.py)",
        status=Status.PASS if ok else Status.FAIL,
        evidence="core/ae_analyst.py exists — live alert data from AlsoEnergy PowerTrack"
                 if ok else "ae_analyst.py not found",
        severity="medium",
    ))
    assert ok


# ── A.16.1.4 — Assessment and decision on events ─────────────────────────────

def test_a16_1_4_supervisor_risk_assessment(C: ResultsCollector):
    supervisor = ROOT / "core" / "supervisor.py"
    hits = grep(r"risk_level|action_required|risk.*assess", supervisor) if supervisor.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.4-A",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Automated risk assessment per agent run via supervisor (risk_level field)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"risk_level assessment at supervisor.py:{hits[0][0]}" if ok
                 else "No risk level assessment found",
        severity="medium",
    ))


def test_a16_1_4_incident_priority_field(C: ResultsCollector):
    hits = grep(r"priority|risk.*level|severity", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.4-B",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Incident severity/priority captured in incident_tracker schema",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"Priority/severity field in schema:{hits[0][0]}" if ok
                 else "No priority/severity field found in incident schema",
        recommendation="Add priority and severity columns to incident_tracker if absent",
        severity="medium",
    ))
    assert ok


# ── A.16.1.5 — Response to incidents ─────────────────────────────────────────

def test_a16_1_5_dispatch_endpoint(C: ResultsCollector):
    hits = grep(r'"/api/om/dispatch"|api_om_dispatch', APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.5-A",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="/api/om/dispatch endpoint enables vendor dispatch for incident response",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Dispatch endpoint at app.py:{hits[0][0]}" if ok
                 else "Dispatch endpoint not found",
        severity="medium",
    ))
    assert ok


def test_a16_1_5_incident_status_tracking(C: ResultsCollector):
    # Schema uses 'MONITORING', 'OPEN', 'RESOLVED' etc. as status values
    hits = grep(r"incident_tracker.*status|status.*DEFAULT.*'[A-Z]", SCHEMA) \
           if SCHEMA.exists() else []
    hits2 = grep(r"status.*TEXT.*DEFAULT|DEFAULT.*MONITORING|DEFAULT.*OPEN", SCHEMA) \
            if SCHEMA.exists() else []
    hits = hits or hits2
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.5-B",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Incident lifecycle status tracked (open/investigating/closed)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"Incident status in schema:{hits[0][0]}" if ok
                 else "No status lifecycle found in incident schema",
        recommendation="Ensure incident_tracker.status tracks open/investigating/resolved/closed",
        severity="medium",
    ))
    assert ok


# ── A.16.1.6 — Learning from incidents ───────────────────────────────────────

def test_a16_1_6_rag_stores_incident_context(C: ResultsCollector):
    rag = ROOT / "core" / "rag_retriever.py"
    hits = grep(r"incident|om_incident|retrieve.*incident", rag) if rag.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.6-A",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="RAG system indexes incident history for organizational learning",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"Incident RAG retrieval at rag_retriever.py:{hits[0][0]}" if ok
                 else "No incident history in RAG system",
        severity="low",
    ))


def test_a16_1_6_run_history_retention(C: ResultsCollector):
    hits = grep(r"runs.*table|CREATE.*TABLE.*runs|INSERT.*INTO.*runs", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.16.1.6-B",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Run history persisted permanently for post-incident analysis",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"runs table in schema:{hits[0][0]}" if ok
                 else "runs table not found — run history may not be persisted",
        recommendation="Implement retention policy: retain run history for minimum 1 year",
        severity="medium",
    ))
    assert ok


# ── A.16.1.7 — Collection of evidence ────────────────────────────────────────

def test_a16_1_7_stdout_stderr_tails_captured(C: ResultsCollector):
    run_hist = ROOT / "core" / "run_history.py"
    stdout = grep(r"stdout_tail", run_hist) if run_hist.exists() else []
    stderr = grep(r"stderr_tail", run_hist) if run_hist.exists() else []
    ok = bool(stdout and stderr)
    C.add(ComplianceResult(
        control_id="A.16.1.7-A",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Agent stdout/stderr captured in run history for forensic investigation",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=("stdout_tail and stderr_tail in run_history.py"
                  if ok else "Output capture incomplete in run_history.py"),
        severity="medium",
    ))
    assert ok


def test_a16_1_7_audit_log_immutable_design(C: ResultsCollector):
    audit = ROOT / "core" / "audit_log.py"
    # Check for INSERT-only (no UPDATE) in audit log
    updates = grep(r"UPDATE.*rbac_audit_log|DELETE.*rbac_audit_log", audit) if audit.exists() else []
    inserts = grep(r"INSERT.*rbac_audit_log|audit_log", audit) if audit.exists() else []
    ok = bool(inserts) and not bool(updates)
    C.add(ComplianceResult(
        control_id="A.16.1.7-B",
        framework="ISO27001",
        category="A.16 — Incident Management",
        title="Audit log is append-only (INSERT only, no UPDATE/DELETE of audit records)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=("Audit log is INSERT-only in audit_log.py"
                  if ok else "Audit log may allow modification — verify no UPDATE/DELETE"),
        recommendation="Revoke UPDATE/DELETE permissions on rbac_audit_log for sipp_app user",
        severity="high",
    ))
    assert ok
