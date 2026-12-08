"""
ISO/IEC 27001:2022 — Annex A.10: Cryptography

A.10.1.1  Policy on the use of cryptographic controls
A.10.1.2  Key management
"""
from __future__ import annotations

import pytest
from tests.compliance.framework import (
    ROOT, ComplianceResult, ResultsCollector, Status,
    grep, grep_dir,
)

pytestmark = pytest.mark.compliance

APP    = ROOT / "dashboard"
INFRA  = ROOT / "infra" / "gcp" / "__main__.py"
CONN   = ROOT / "db" / "connection.py"
DEPLOY = ROOT / "deploy.py"
REQS   = ROOT / "requirements.txt"


# ── A.10.1.1 — Cryptographic controls ────────────────────────────────────────

def test_a10_1_1_passwords_hashed_pbkdf2(C: ResultsCollector):
    hits = grep(r"generate_password_hash|pbkdf2|werkzeug.security", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.10.1.1-A",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="Passwords hashed with PBKDF2 (werkzeug.security) — no plaintext storage",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"PBKDF2 hashing at app.py:{hits[0][0]}" if ok
                 else "No cryptographic password hashing found",
        severity="critical",
    ))
    assert ok


def test_a10_1_1_db_tls_enforced(C: ResultsCollector):
    hits = grep(r"sslmode.*require|sslmode=require", CONN) if CONN.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.10.1.1-B",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="Database connections encrypted in transit (sslmode=require)",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"TLS required at db/connection.py:{hits[0][0]}" if ok
                 else "No TLS enforcement for DB connections",
        severity="critical",
    ))
    assert ok


def test_a10_1_1_https_tls_on_load_balancer(C: ResultsCollector):
    hits = grep(r'protocol.*"HTTPS"|TargetHttpsProxy|ssl.*certificate', INFRA) if INFRA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.10.1.1-C",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="HTTPS/TLS enforced on load balancer (Google-managed certificate)",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=f"HTTPS config at infra/gcp/__main__.py:{hits[0][0]}" if ok
                 else "HTTPS config not found — verify TLS at LB manually",
        severity="critical",
    ))


def test_a10_1_1_flask_secret_key_from_env(C: ResultsCollector):
    hits_env = grep(r"SECRET_KEY.*environ|os\.environ.*SECRET|getenv.*SECRET", APP)
    hits_hardcoded = grep(r'SECRET_KEY\s*=\s*["\'][a-z0-9]{6,}', APP)
    hardcoded = any("changeme" not in line.lower() and "test" not in line.lower()
                    for _, line in hits_hardcoded)
    ok = bool(hits_env) and not hardcoded
    C.add(ComplianceResult(
        control_id="A.10.1.1-D",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="Flask SECRET_KEY loaded from environment (not hardcoded)",
        status=Status.PASS if ok else Status.FAIL,
        evidence="SECRET_KEY loaded from environment variable" if ok
                 else "Flask SECRET_KEY may be hardcoded — verify in app.py",
        severity="critical",
    ))
    assert ok


def test_a10_1_1_session_signing(C: ResultsCollector):
    hits = grep(r"app\.secret_key|SECRET_KEY|DASHBOARD_SECRET_KEY", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.10.1.1-E",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="Flask sessions cryptographically signed with secret key",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Session signing key configured at app.py:{hits[0][0]}" if ok
                 else "No session signing key found",
        severity="high",
    ))
    assert ok


def test_a10_1_1_hsts_max_age(C: ResultsCollector):
    hits = grep(r"max-age=31536000|max.age.*31536", APP)
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.10.1.1-F",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="HSTS max-age set to one year (31536000 seconds)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"HSTS max-age=31536000 at app.py:{hits[0][0]}" if ok
                 else "HSTS max-age less than 1 year or absent",
        recommendation="Set Strict-Transport-Security: max-age=31536000; includeSubDomains",
        severity="high",
    ))
    assert ok


# ── A.10.1.2 — Key management ─────────────────────────────────────────────────

def test_a10_1_2_secrets_in_secret_manager(C: ResultsCollector):
    hits = grep(r"secret.manager|SecretManager|_sec_env|secret_id", INFRA) if INFRA.exists() else []
    hits2 = grep(r"secret.manager|google-cloud-secret-manager", DEPLOY) if DEPLOY.exists() else []
    ok = bool(hits or hits2)
    C.add(ComplianceResult(
        control_id="A.10.1.2-A",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="Cryptographic keys and secrets managed via GCP Secret Manager",
        status=Status.PASS if ok else Status.FAIL,
        evidence=(f"Secret Manager used in {'infra' if hits else 'deploy'} config"
                  if ok else "No Secret Manager usage found"),
        severity="critical",
    ))
    assert ok


def test_a10_1_2_no_secrets_in_source(C: ResultsCollector):
    import re
    # Check key source files for real secret patterns
    files_to_check = [
        ROOT / "core" / "gemini_helper.py",
        ROOT / "core" / "llm_client.py",
        ROOT / "office_manager.py",
    ]
    real_secret_pattern = re.compile(r'AIzaSy[A-Za-z0-9_-]{30,}|sk-[A-Za-z0-9]{40,}')
    found_secrets = []
    for f in files_to_check:
        if f.exists():
            content = f.read_text(encoding="utf-8", errors="ignore")
            if real_secret_pattern.search(content):
                found_secrets.append(f.name)
    ok = not found_secrets
    C.add(ComplianceResult(
        control_id="A.10.1.2-B",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="No hardcoded API keys or secrets in core Python source files",
        status=Status.PASS if ok else Status.FAIL,
        evidence="No hardcoded secrets found in core/*.py" if ok
                 else f"Possible secrets in: {found_secrets}",
        severity="critical",
    ))
    assert ok


def test_a10_1_2_secret_rotation_capability(C: ResultsCollector):
    hits = grep(r"version.*latest|secret.*version|latest.*version", INFRA) if INFRA.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.10.1.2-C",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="Secret rotation supported (Secret Manager version=latest pattern)",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=(f"Secret version=latest at infra/gcp:{hits[0][0]}"
                  if ok else "Secret rotation pattern not found — verify Secret Manager versioning"),
        recommendation="Document key rotation procedures; schedule annual rotation",
        severity="medium",
    ))


def test_a10_1_2_random_token_generation(C: ResultsCollector):
    hits = grep_dir(r"secrets\.token|os\.urandom|token_hex|token_urlsafe",
                    ROOT / "scripts")
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="A.10.1.2-D",
        framework="ISO27001",
        category="A.10 — Cryptography",
        title="Cryptographically secure random tokens generated with secrets module",
        status=Status.PASS if ok else Status.MANUAL,
        evidence=(f"secrets.token* found in {hits[0][0].name}:{hits[0][1]}"
                  if ok else "No cryptographic RNG usage found — verify password reset tokens"),
        recommendation="Use secrets.token_urlsafe() for any generated tokens or temporary passwords",
        severity="medium",
    ))
