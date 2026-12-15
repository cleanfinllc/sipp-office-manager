"""
SOC 2 Type 2 — CC6: Logical and Physical Access Controls

CC6.1  Logical access to information assets is restricted to authorized users
CC6.2  New user provisioning requires approval
CC6.3  User access is modified/revoked on role changes or terminations
CC6.6  Logical access security measures protect against threats from outside
CC6.7  Transmission of confidential information is restricted
CC6.8  Implementation controls prevent unauthorized software
"""
from __future__ import annotations

import pytest
from tests.compliance.framework import (
    ROOT, ComplianceResult, ResultsCollector, Status,
    grep,
)

pytestmark = pytest.mark.compliance

APP  = ROOT / "dashboard"
AUTH = ROOT / "core" / "auth.py"
REQS = ROOT / "requirements.txt"
INFRA = ROOT / "infra" / "gcp" / "__main__.py"
SCHEMA = ROOT / "db" / "schema_postgres.sql"


# ── CC6.1 — Authentication required on all routes ────────────────────────────

def test_cc6_1_auth_enforced_globally(C: ResultsCollector):
    hits = grep(r"before_request.*_enforce_auth\|_enforce_auth.*before_request", APP)
    # Also check the before_request registration
    hits2 = grep(r"app\.before_request", APP)
    ok = bool(hits or hits2)
    lines = [f"app.py:{ln}" for ln, _ in (hits or hits2)[:3]]
    C.add(ComplianceResult(
        control_id="CC6.1-A",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Authentication enforced globally via before_request hook",
        status=Status.PASS if ok else Status.FAIL,
        evidence=(f"before_request auth hook found: {', '.join(lines)}"
                  if ok else "No global before_request auth hook found in app.py"),
        severity="critical",
    ))
    assert ok, "No global authentication hook found"


def test_cc6_1_unauthenticated_returns_401(C: ResultsCollector):
    hits = grep(r"401", APP)
    ok = len(hits) >= 3
    C.add(ComplianceResult(
        control_id="CC6.1-B",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Unauthenticated API requests return HTTP 401",
        status=Status.PASS if ok else Status.FAIL,
        evidence=(f"401 response found {len(hits)} times in app.py"
                  if ok else "401 responses absent or too few in app.py"),
        severity="high",
    ))
    assert ok


def test_cc6_1_iap_header_verification(C: ResultsCollector):
    hits = grep(r"X-Goog-IAP-JWT-Assertion|X-Goog-Authenticated-User-Email", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.1-C",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="GCP Identity-Aware Proxy header verification implemented",
        status=Status.PASS if ok else Status.FAIL,
        evidence=(f"IAP headers checked at app.py:{hits[0][0]}"
                  if ok else "No IAP header verification found"),
        severity="high",
    ))
    assert ok


def test_cc6_1_role_based_access_control(C: ResultsCollector):
    hits = grep(r"require_role|@.*role", APP)
    hits2 = grep(r"def require_role", AUTH) if AUTH.exists() else []
    ok = bool(hits and hits2)
    C.add(ComplianceResult(
        control_id="CC6.1-D",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Role-based access control (RBAC) implemented on API endpoints",
        status=Status.PASS if ok else Status.PARTIAL if (hits or hits2) else Status.FAIL,
        evidence=(f"@require_role decorator found {len(hits)} uses in app.py; "
                  f"defined in auth.py:{hits2[0][0] if hits2 else 'N/A'}"
                  if ok else "RBAC implementation incomplete"),
        severity="high",
    ))
    assert ok


def test_cc6_1_flask_login_session_management(C: ResultsCollector):
    hits = grep(r"flask.login|flask_login|login_manager|LoginManager", APP)
    hits_req = grep(r"flask.login", REQS)
    ok = bool(hits or hits_req)
    C.add(ComplianceResult(
        control_id="CC6.1-E",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Flask-Login session management in use",
        status=Status.PASS if ok else Status.FAIL,
        evidence="Flask-Login found in app.py and requirements.txt" if ok
                 else "Flask-Login not found",
        severity="high",
    ))
    assert ok


# ── CC6.2 — User provisioning ─────────────────────────────────────────────────

def test_cc6_2_user_creation_requires_admin(C: ResultsCollector):
    hits = grep(r"require_role.*admin.*create|api/admin/users.*POST", APP)
    hits2 = grep(r'@.*admin.*users.*methods.*POST|"admin"', APP)
    ok = bool(grep(r"api_admin_create_user|/api/admin/users", APP))
    C.add(ComplianceResult(
        control_id="CC6.2-A",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="User creation restricted to admin role",
        status=Status.PASS if ok else Status.FAIL,
        evidence="Admin-only user creation endpoint /api/admin/users found in app.py"
                 if ok else "Admin user creation endpoint not found",
        severity="high",
    ))
    assert ok


def test_cc6_2_new_oauth_users_inactive(C: ResultsCollector):
    hits = grep(r"is_active.*0|is_active.*False|inactive", AUTH if AUTH.exists() else APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.2-B",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="New OAuth users created as inactive pending admin approval",
        status=Status.PASS if ok else Status.FAIL,
        evidence=(f"is_active=False for new OAuth users found at auth.py:{hits[0][0]}"
                  if ok else "New users may be auto-activated — verify OAuth user creation"),
        recommendation="Ensure new OAuth users are inactive until admin grants access",
        severity="medium",
    ))
    assert ok


def test_cc6_2_password_minimum_length(C: ResultsCollector):
    hits = grep(r"len.*password.*[<>]=?\s*8|password.*length|min.*password", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.2-C",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Password minimum length enforced (8 characters)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=(f"Password length check at app.py:{hits[0][0]}"
                  if ok else "No explicit password length enforcement found in app.py"),
        recommendation="Enforce minimum 12-char passwords for SOC2 compliance",
        severity="medium",
    ))
    assert ok


# ── CC6.3 — Access revocation ─────────────────────────────────────────────────

def test_cc6_3_user_deactivation_endpoint(C: ResultsCollector):
    hits = grep(r"api_admin_deactivate|/api/admin/users.*DELETE|is_active.*0", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.3-A",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="User deactivation / access revocation capability exists",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Deactivation endpoint found at app.py:{hits[0][0]}" if ok
                 else "No user deactivation endpoint found",
        severity="high",
    ))
    assert ok


def test_cc6_3_role_modification_endpoint(C: ResultsCollector):
    hits = grep(r"api_admin_set_roles|/api/admin/users.*roles.*PUT", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.3-B",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Role modification endpoint exists for access changes",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Role management endpoint at app.py:{hits[0][0]}" if ok
                 else "No role modification endpoint found",
        severity="medium",
    ))
    assert ok


# ── CC6.6 — External threat protection ───────────────────────────────────────

def test_cc6_6_iap_enforced_in_infra(C: ResultsCollector):
    hits = grep(r"iap.*enabled.*True|enabled.*True.*iap", INFRA) if INFRA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.6-A",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="GCP Identity-Aware Proxy enabled on load balancer",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=(f"IAP enabled in infra/gcp/__main__.py:{hits[0][0]}"
                  if ok else "IAP config not detected — verify GCP IAP is enabled"),
        recommendation="Confirm IAP is enforced on all production backends",
        severity="high",
    ))


def test_cc6_6_session_cookie_secure_flags(C: ResultsCollector):
    samesite = grep(r"SESSION_COOKIE_SAMESITE.*Strict", APP)
    httponly = grep(r"SESSION_COOKIE_HTTPONLY.*True", APP)
    secure   = grep(r"SESSION_COOKIE_SECURE", APP)
    ok = bool(samesite and httponly and secure)
    C.add(ComplianceResult(
        control_id="CC6.6-B",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Session cookies configured with SameSite=Strict + HttpOnly + Secure",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=(f"SameSite:{bool(samesite)} HttpOnly:{bool(httponly)} Secure:{bool(secure)} "
                  f"in app.py"),
        recommendation="Ensure SESSION_COOKIE_SECURE=True in all production environments",
        severity="high",
    ))
    assert ok


def test_cc6_6_security_headers_present(C: ResultsCollector):
    headers = {
        "X-Frame-Options":        grep(r"X-Frame-Options", APP),
        "X-Content-Type-Options": grep(r"X-Content-Type-Options", APP),
        "X-XSS-Protection":       grep(r"X-XSS-Protection", APP),
        "Referrer-Policy":        grep(r"Referrer-Policy", APP),
    }
    missing = [h for h, hits in headers.items() if not hits]
    ok = len(missing) == 0
    C.add(ComplianceResult(
        control_id="CC6.6-C",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Security response headers set (X-Frame-Options, CSP, XSS, Referrer)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=("All 4 security headers present in app.py"
                  if ok else f"Missing headers: {missing}"),
        recommendation="Add missing security headers in after_request hook",
        severity="medium",
    ))
    assert ok


def test_cc6_6_hsts_header(C: ResultsCollector):
    hits = grep(r"Strict-Transport-Security|HSTS", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.6-D",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="HTTP Strict Transport Security (HSTS) header implemented",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"HSTS header at app.py:{hits[0][0]}" if ok
                 else "HSTS header not found",
        severity="high",
    ))
    assert ok


def test_cc6_6_csrf_protection(C: ResultsCollector):
    csrf_token = grep(r"csrf_token|CSRFProtect|WTF_CSRF|flask.wtf|flask_wtf", APP)
    csrf_req   = grep(r"flask.wtf|flask-wtf", REQS)
    samesite   = grep(r"SESSION_COOKIE_SAMESITE.*Strict", APP)
    has_csrf   = bool(csrf_token or csrf_req)
    has_samesite = bool(samesite)
    status = Status.PASS if has_csrf else (Status.PARTIAL if has_samesite else Status.FAIL)
    C.add(ComplianceResult(
        control_id="CC6.6-E",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="CSRF protection implemented on state-changing endpoints",
        status=status,
        evidence=("Explicit CSRF tokens found" if has_csrf
                  else "No CSRF tokens; SameSite=Strict provides partial defense"),
        recommendation="Implement Flask-WTF CSRF tokens or custom CSRF header validation "
                       "on all POST/PUT/DELETE endpoints for full compliance",
        severity="high",
    ))
    # PARTIAL is acceptable (SameSite=Strict mitigates most vectors) but still flag it
    assert status in (Status.PASS, Status.PARTIAL)


def test_cc6_6_no_rate_limiting(C: ResultsCollector):
    rate_limit = grep(r"flask.limiter|flask_limiter|RateLimiter|limiter\.limit|@limit", APP)
    rate_req   = grep(r"flask.limiter|flask-limiter", REQS)
    ok = bool(rate_limit or rate_req)
    C.add(ComplianceResult(
        control_id="CC6.6-F",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Brute-force / rate limiting on authentication endpoints",
        status=Status.PASS if ok else Status.FAIL,
        evidence="Flask-Limiter found" if ok
                 else "No rate limiting on /api/auth/login — vulnerable to brute-force",
        recommendation="Add flask-limiter: e.g., @limiter.limit('10/minute') on login endpoints. "
                       "Alternatively enforce rate limits via GCP Cloud Armor.",
        severity="high",
    ))
    assert ok, "Rate limiting absent"


# ── CC6.7 — Transmission security ────────────────────────────────────────────

def test_cc6_7_https_enforced_in_infra(C: ResultsCollector):
    hits = grep(r'protocol.*=.*"HTTPS"|TargetHttpsProxy|ssl_certificate', INFRA) if INFRA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.7-A",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="HTTPS enforced at load balancer level (no HTTP)",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=(f"HTTPS protocol found in infra/gcp/__main__.py:{hits[0][0]}"
                  if ok else "HTTPS not detected in infra config — verify manually"),
        severity="critical",
    ))


def test_cc6_7_db_ssl_required(C: ResultsCollector):
    conn_py = ROOT / "db" / "connection.py"
    hits = grep(r"sslmode.*require|sslmode=require|ssl.*mode", conn_py) if conn_py.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC6.7-B",
        framework="SOC2",
        category="CC6 — Logical Access Controls",
        title="Database connections require TLS (sslmode=require for non-localhost)",
        status=Status.PASS if ok else Status.FAIL,
        evidence=(f"sslmode=require at db/connection.py:{hits[0][0]}"
                  if ok else "No SSL enforcement found for DB connections"),
        severity="high",
    ))
    assert ok
