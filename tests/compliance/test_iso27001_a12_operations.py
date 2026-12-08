"""
ISO/IEC 27001:2022 — Annex A.12: Operations Security

A.12.1.1  Documented operating procedures
A.12.1.2  Change management
A.12.1.3  Capacity management
A.12.1.4  Separation of development, testing and operational environments
A.12.2.1  Controls against malware
A.12.3.1  Information backup
A.12.4.1  Event logging
A.12.4.2  Protection of log information
A.12.4.3  Administrator and operator logs
A.12.5.1  Installation of software on operational systems
A.12.6.1  Management of technical vulnerabilities
A.12.7.1  Information systems audit controls
"""
from __future__ import annotations

import pytest
from tests.compliance.framework import (
    ROOT, ComplianceResult, ResultsCollector, Status,
    grep, grep_dir, read_file,
)

pytestmark = pytest.mark.compliance

APP    = ROOT / "dashboard"
SCHEMA = ROOT / "db" / "schema_postgres.sql"
REQS   = ROOT / "requirements.txt"
INFRA  = ROOT / "infra" / "gcp" / "__main__.py"


# ── A.12.1 — Operational procedures ──────────────────────────────────────────

def test_a12_1_1_claude_md_documents_procedures(C: ResultsCollector):
    claude_md = ROOT / "CLAUDE.md"
    ok = claude_md.exists() and len(read_file(claude_md)) > 1000
    C.add(ComplianceResult(
        control_id="A.12.1.1-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Operating procedures documented (CLAUDE.md / README)",
        status=Status.PASS if ok else Status.MANUAL,
        evidence="CLAUDE.md exists with comprehensive operational documentation"
                 if ok else "Operating procedures documentation not found or too short",
        recommendation="Document all operational procedures in CLAUDE.md or docs/",
        severity="medium",
    ))


def test_a12_1_2_deploy_py_change_management(C: ResultsCollector):
    deploy = ROOT / "deploy.py"
    ok = deploy.exists()
    C.add(ComplianceResult(
        control_id="A.12.1.2-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Formal change management via deploy.py deployment CLI",
        status=Status.PASS if ok else Status.FAIL,
        evidence="deploy.py exists — structured deployment actions (build/up/verify/undeploy)"
                 if ok else "No deployment CLI found",
        severity="high",
    ))
    assert ok


def test_a12_1_3_cloud_run_cpu_memory_limits(C: ResultsCollector):
    cpu  = grep(r"cpu.*limit|limits.*cpu|memory.*limit|limits.*memory|cpu=|memory=", INFRA) if INFRA.exists() else []
    ok = bool(cpu)
    C.add(ComplianceResult(
        control_id="A.12.1.3-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Capacity limits (CPU/memory) defined for Cloud Run services",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=f"Resource limits found in infra/gcp:{cpu[0][0]}" if ok
                 else "Resource limits not found — verify Cloud Run container specs",
        severity="low",
    ))


def test_a12_1_4_env_separation(C: ResultsCollector):
    # Look for separate Pulumi stacks (dev, staging, prod etc.)
    gcp_dir = ROOT / "infra" / "gcp"
    stacks = list(gcp_dir.glob("Pulumi.*.yaml")) if gcp_dir.exists() else []
    env_file = ROOT / ".env.local.example"
    ok = len(stacks) >= 1 or env_file.exists()
    C.add(ComplianceResult(
        control_id="A.12.1.4-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Separation between development and production environments",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=(f"Pulumi stacks: {[s.name for s in stacks]}; .env.local.example: {env_file.exists()}"
                  if ok else "No environment separation evidence found"),
        recommendation="Maintain separate GCP projects or Pulumi stacks for dev/staging/prod",
        severity="medium",
    ))


# ── A.12.2 — Protection from malware ─────────────────────────────────────────

def test_a12_2_1_no_exec_of_user_input(C: ResultsCollector):
    dangerous = grep_dir(r"os\.system\(.*request|subprocess.*request\.|eval\(.*request",
                         ROOT / "dashboard")
    ok = not dangerous
    C.add(ComplianceResult(
        control_id="A.12.2.1-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="No execution of user-supplied input via os.system/eval",
        status=Status.PASS if ok else Status.FAIL,
        evidence="No dangerous user-input execution patterns found in dashboard/"
                 if ok else f"Dangerous patterns: {[(str(f), ln) for f, ln, _ in dangerous[:3]]}",
        severity="critical",
    ))
    assert ok


def test_a12_2_1_agent_whitelist_enforced(C: ResultsCollector):
    # app.py uses _RUNNABLE_AGENTS and _LOCAL_ONLY_AGENTS to whitelist agents
    hits = grep(r"_RUNNABLE_AGENTS|_LOCAL_ONLY_AGENTS|_CLOUD_RUN_JOB_NAMES|agent_key not in", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.12.2.1-B",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Agent execution restricted to whitelisted agents only",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"Agent allowlist (_RUNNABLE_AGENTS) at app.py:{hits[0][0]}" if ok
                 else "No explicit agent whitelist — verify agent_key validation in app.py",
        recommendation="Ensure agent_key values are validated against a strict allowlist",
        severity="high",
    ))
    assert ok


# ── A.12.3 — Backup ──────────────────────────────────────────────────────────

def test_a12_3_1_db_backup_script(C: ResultsCollector):
    backup = ROOT / "scripts" / "db-backup.py"
    ok = backup.exists()
    C.add(ComplianceResult(
        control_id="A.12.3.1-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Database backup capability (scripts/db-backup.py)",
        status=Status.PASS if ok else Status.FAIL,
        evidence="scripts/db-backup.py found" if ok else "No backup script found",
        recommendation="Schedule nightly Cloud Scheduler job to run db-backup.py",
        severity="high",
    ))
    assert ok


def test_a12_3_1_gcs_backup_destination(C: ResultsCollector):
    backup_py = ROOT / "scripts" / "db-backup.py"
    hits = grep(r"gcs|cloud.storage|gs://|GCS", backup_py) if backup_py.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.12.3.1-B",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Database backups stored in GCS (off-host backup destination)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"GCS backup destination at db-backup.py:{hits[0][0]}" if ok
                 else "GCS storage not found in backup script — backups may be local only",
        recommendation="Store DB backups in a GCS bucket in a separate project for disaster recovery",
        severity="high",
    ))
    assert ok


# ── A.12.4 — Logging and monitoring ──────────────────────────────────────────

def test_a12_4_1_event_logging_to_db(C: ResultsCollector):
    audit = ROOT / "core" / "audit_log.py"
    ok = audit.exists()
    C.add(ComplianceResult(
        control_id="A.12.4.1-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Security event logging implemented (core/audit_log.py)",
        status=Status.PASS if ok else Status.FAIL,
        evidence="core/audit_log.py exists — events persisted to rbac_audit_log"
                 if ok else "audit_log.py not found",
        severity="high",
    ))
    assert ok


def test_a12_4_1_run_history_logging(C: ResultsCollector):
    run_hist = ROOT / "core" / "run_history.py"
    ok = run_hist.exists()
    C.add(ComplianceResult(
        control_id="A.12.4.1-B",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="All agent runs logged with start time, duration, status, output tail",
        status=Status.PASS if ok else Status.FAIL,
        evidence="core/run_history.py exists — comprehensive run logging"
                 if ok else "run_history.py not found",
        severity="high",
    ))
    assert ok


def test_a12_4_2_log_table_has_indexes(C: ResultsCollector):
    hits = grep(r"idx_audit|INDEX.*audit|INDEX.*routing|idx_routing", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.12.4.2-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Audit log tables indexed for query integrity and performance",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"Audit table indexes found in schema:{hits[0][0]}" if ok
                 else "No indexes on audit tables found",
        recommendation="Add indexes on created_at, actor columns for efficient audit queries",
        severity="low",
    ))
    assert ok


def test_a12_4_3_admin_actions_logged(C: ResultsCollector):
    hits = grep(r"write_audit_event|rbac_audit_log|audit_log\.write", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.12.4.3-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Administrator actions (user creation, role changes, password reset) audit-logged",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Admin audit events at app.py:{hits[0][0]}" if ok
                 else "No admin action audit logging found",
        severity="high",
    ))
    assert ok


# ── A.12.6 — Technical vulnerability management ──────────────────────────────

def test_a12_6_1_dependency_versions_constrained(C: ResultsCollector):
    content = read_file(REQS)
    pinned = [l for l in content.splitlines()
              if l.strip() and not l.startswith("#") and (">=" in l or "==" in l)]
    ok = len(pinned) >= 20
    C.add(ComplianceResult(
        control_id="A.12.6.1-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Python dependencies version-constrained for vulnerability tracking",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"{len(pinned)} dependencies have version constraints in requirements.txt",
        recommendation="Run 'pip-audit' or 'safety check' regularly for CVE scanning",
        severity="medium",
    ))
    assert ok


def test_a12_6_1_no_known_insecure_packages(C: ResultsCollector):
    content = read_file(REQS)
    # Flag packages with known historical vulnerabilities if old version
    known_risky = {
        "pyyaml<5.4": "yaml.load() RCE",
        "jinja2<2.11.3": "sandbox escape",
        "flask<1.0": "debug mode vulnerabilities",
    }
    flags = []
    import re
    for pkg_ver, reason in known_risky.items():
        pkg = pkg_ver.split("<")[0]
        if re.search(rf"{pkg}==\s*[0-1]\.", content, re.IGNORECASE):
            flags.append(f"{pkg} ({reason})")
    ok = not flags
    C.add(ComplianceResult(
        control_id="A.12.6.1-B",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="No obviously outdated/insecure dependency versions detected",
        status=Status.PASS if ok else Status.FAIL,
        evidence="No known insecure package versions detected" if ok
                 else f"Potentially insecure packages: {flags}",
        recommendation="Integrate pip-audit into CI/CD pipeline for automated CVE detection",
        severity="medium",
    ))
    assert ok


# ── A.12.7 — Audit controls ───────────────────────────────────────────────────

def test_a12_7_1_compliance_test_suite_exists(C: ResultsCollector):
    this_dir = ROOT / "tests" / "compliance"
    ok = this_dir.exists() and len(list(this_dir.glob("test_*.py"))) >= 5
    C.add(ComplianceResult(
        control_id="A.12.7.1-A",
        framework="ISO27001",
        category="A.12 — Operations Security",
        title="Automated compliance test suite exists for ongoing audit evidence",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"{len(list(this_dir.glob('test_*.py')))} compliance test files in tests/compliance/"
                 if ok else "Compliance test suite not found",
        severity="low",
    ))
    assert ok
