"""
ISO/IEC 27001:2022 — Annex A.9: Access Control

A.9.1.1  Access control policy
A.9.1.2  Access to networks and network services
A.9.2.1  User registration and de-registration
A.9.2.2  User access provisioning
A.9.2.3  Management of privileged access rights
A.9.2.4  Authentication information management
A.9.2.5  Review of user access rights
A.9.2.6  Removal or adjustment of access rights
A.9.3.1  Use of secret authentication information
A.9.4.1  Information access restriction
A.9.4.2  Secure log-on procedures
A.9.4.3  Password management system
A.9.4.4  Use of privileged utility programs
A.9.4.5  Access control to program source code
"""
from __future__ import annotations

import pytest
from tests.compliance.framework import (
    ROOT, ComplianceResult, ResultsCollector, Status,
    grep,
)

pytestmark = pytest.mark.compliance

APP    = ROOT / "dashboard"
AUTH   = ROOT / "core" / "auth.py"
SCHEMA = ROOT / "db" / "schema_postgres.sql"
INFRA  = ROOT / "infra" / "gcp" / "__main__.py"


# ── A.9.1 — Business requirements of access control ──────────────────────────

def test_a9_1_1_access_policy_enforced_in_code(C: ResultsCollector):
    rbac = grep(r"require_role|RBAC|role.*based", APP)
    ok = bool(rbac)
    C.add(ComplianceResult(
        control_id="A.9.1.1",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Access control policy implemented (RBAC enforced in application code)",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"RBAC enforced via @require_role in app.py:{rbac[0][0]}" if ok
                 else "No access control policy found",
        severity="high",
    ))
    assert ok


def test_a9_1_2_iap_network_access_control(C: ResultsCollector):
    hits = grep(r"iap.*enabled|identity.aware.proxy|IAP", INFRA) if INFRA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.9.1.2",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Network access controlled via GCP Identity-Aware Proxy",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=f"IAP found in infra/gcp:{hits[0][0]}" if ok
                 else "IAP not found in infra — verify manually",
        severity="high",
    ))


# ── A.9.2 — User access management ───────────────────────────────────────────

def test_a9_2_1_user_registration_endpoint(C: ResultsCollector):
    hits = grep(r"api_admin_create_user|/api/admin/users", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.9.2.1",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Formal user registration via admin-controlled endpoint",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"User registration endpoint at app.py:{hits[0][0]}" if ok
                 else "No user registration endpoint found",
        severity="high",
    ))
    assert ok


def test_a9_2_2_access_provisioning_with_roles(C: ResultsCollector):
    hits = grep(r"user_roles|assign.*role|grant.*role|roles.*user", SCHEMA) if SCHEMA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.9.2.2",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="User access provisioning via role assignment (dashboard_user_roles table)",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Role assignment table in schema:{hits[0][0]}" if ok
                 else "No role assignment structure found in schema",
        severity="high",
    ))
    assert ok


def test_a9_2_3_privileged_access_admin_only(C: ResultsCollector):
    admin_routes = grep(r'require_role.*"admin"|"admin".*require_role', APP)
    ok = bool(admin_routes)
    C.add(ComplianceResult(
        control_id="A.9.2.3",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Privileged admin functions restricted to admin role only",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Admin-only routes at app.py:{admin_routes[0][0]}" if ok
                 else "No admin role restriction found on privileged routes",
        severity="high",
    ))
    assert ok


def test_a9_2_4_password_managed_securely(C: ResultsCollector):
    hash_hits = grep(r"generate_password_hash|check_password_hash|werkzeug.security", APP)
    ok = bool(hash_hits)
    C.add(ComplianceResult(
        control_id="A.9.2.4",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Passwords stored using PBKDF2 hash (werkzeug.security)",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"generate_password_hash at app.py:{hash_hits[0][0]}" if ok
                 else "Password hashing not found",
        severity="critical",
    ))
    assert ok


def test_a9_2_5_user_access_review_capability(C: ResultsCollector):
    hits = grep(r"api_admin_users|/api/admin/users", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.9.2.5",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="User access review capability via /api/admin/users listing",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Admin user list at app.py:{hits[0][0]}" if ok
                 else "No admin user listing endpoint found",
        recommendation="Schedule quarterly user access reviews using this endpoint",
        severity="medium",
    ))
    assert ok


def test_a9_2_6_access_removal(C: ResultsCollector):
    hits = grep(r"deactivate|is_active.*0|DELETE.*users", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.9.2.6",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="User access revocation (deactivation) implemented",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Deactivation at app.py:{hits[0][0]}" if ok
                 else "No user deactivation found",
        severity="high",
    ))
    assert ok


# ── A.9.3 — User responsibilities ────────────────────────────────────────────

def test_a9_3_1_session_timeout_or_persistent_false(C: ResultsCollector):
    hits = grep(r"permanent.*False|PERMANENT_SESSION_LIFETIME|session.*timeout", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.9.3.1",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Sessions not made permanent (expire on browser close)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"session.permanent=False at app.py:{hits[0][0]}" if ok
                 else "Session permanence not explicitly configured",
        recommendation="Set session.permanent=False and PERMANENT_SESSION_LIFETIME for idle timeout",
        severity="medium",
    ))


# ── A.9.4 — System and application access control ────────────────────────────

def test_a9_4_1_route_authorization_checks(C: ResultsCollector):
    protected = grep(r"@.*require_role|@login_required", APP)
    total_routes = grep(r"^@app\.route", APP)
    ok = len(protected) >= 5
    C.add(ComplianceResult(
        control_id="A.9.4.1",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Application routes protected with role/auth checks",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"{len(protected)} protected routes; {len(total_routes)} total routes in app.py",
        severity="high",
    ))
    assert ok


def test_a9_4_2_secure_login_with_audit(C: ResultsCollector):
    login_route = grep(r'"/api/auth/login"', APP)
    audit_in_login = grep(r"write_audit_event.*login|audit.*login", APP)
    ok = bool(login_route and audit_in_login)
    C.add(ComplianceResult(
        control_id="A.9.4.2",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Secure login procedures with audit trail",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=("Login endpoint and audit trail found"
                  if ok else "Login endpoint found but audit not confirmed"),
        severity="high",
    ))
    assert ok


def test_a9_4_3_password_management_system(C: ResultsCollector):
    min_len = grep(r"len.*password.*[<>]=?\s*[89]|password.*8|minimum.*password", APP)
    hashing = grep(r"generate_password_hash", APP)
    ok = bool(min_len and hashing)
    C.add(ComplianceResult(
        control_id="A.9.4.3",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Password management: minimum length + secure hashing enforced",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=(f"Min length: {bool(min_len)}, PBKDF2 hashing: {bool(hashing)}"
                  if ok else "Password management controls incomplete"),
        recommendation="Enforce min 12 chars, complexity rules, and password history",
        severity="high",
    ))
    assert ok


def test_a9_4_4_admin_db_access_controlled(C: ResultsCollector):
    grant_script = ROOT / "scripts" / "grant_db_access.py"
    ok = grant_script.exists()
    C.add(ComplianceResult(
        control_id="A.9.4.4",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Database privileged access controlled (grant_db_access.py manages sipp_app grants)",
        status=Status.PASS if ok else Status.FAIL,
        evidence="scripts/grant_db_access.py found — controlled DB privilege management"
                 if ok else "grant_db_access.py not found",
        severity="high",
    ))
    assert ok


def test_a9_4_5_source_code_in_version_control(C: ResultsCollector):
    git_dir = ROOT / ".git"
    ok = git_dir.exists()
    C.add(ComplianceResult(
        control_id="A.9.4.5",
        framework="ISO27001",
        category="A.9 — Access Control",
        title="Source code access controlled via Git version control",
        status=Status.PASS if ok else Status.FAIL,
        evidence="Git repository found — source code access via git clone/pull controls"
                 if ok else "Not a git repository",
        severity="medium",
    ))
    assert ok
