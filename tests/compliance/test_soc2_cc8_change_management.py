"""
SOC 2 Type 2 — CC8: Change Management

CC8.1  Changes to infrastructure, data, software, and procedures are authorized,
       designed, developed, configured, documented, tested, approved, and implemented
"""
from __future__ import annotations

import pytest
from tests.compliance.framework import (
    ROOT, ComplianceResult, ResultsCollector, Status,
    grep, read_file,
)

pytestmark = pytest.mark.compliance

DEPLOY   = ROOT / "deploy.py"
INFRA    = ROOT / "infra" / "gcp" / "__main__.py"
REQS     = ROOT / "requirements.txt"
GITIGNORE = ROOT / ".gitignore"


# ── CC8.1 — Authorized change management ─────────────────────────────────────

def test_cc8_1_git_history_exists(C: ResultsCollector):
    git_dir = ROOT / ".git"
    ok = git_dir.exists()
    C.add(ComplianceResult(
        control_id="CC8.1-A",
        framework="SOC2",
        category="CC8 — Change Management",
        title="Version control (Git) in use for all code changes",
        status=Status.PASS if ok else Status.FAIL,
        evidence=".git directory present — all changes tracked via git commits"
                 if ok else "Not a git repository",
        severity="high",
    ))
    assert ok


def test_cc8_1_infrastructure_as_code(C: ResultsCollector):
    ok = INFRA.exists()
    C.add(ComplianceResult(
        control_id="CC8.1-B",
        framework="SOC2",
        category="CC8 — Change Management",
        title="Infrastructure defined as code (Pulumi IaC — infra/gcp/__main__.py)",
        status=Status.PASS if ok else Status.FAIL,
        evidence="infra/gcp/__main__.py exists — GCP infrastructure fully in code"
                 if ok else "No IaC file found for GCP infrastructure",
        severity="high",
    ))
    assert ok


def test_cc8_1_deployment_cli_exists(C: ResultsCollector):
    ok = DEPLOY.exists()
    C.add(ComplianceResult(
        control_id="CC8.1-C",
        framework="SOC2",
        category="CC8 — Change Management",
        title="Deployment CLI (deploy.py) enforces controlled deployment process",
        status=Status.PASS if ok else Status.FAIL,
        evidence="deploy.py exists — structured deployment with action flags"
                 if ok else "No deployment CLI found",
        severity="medium",
    ))
    assert ok


def test_cc8_1_image_digest_pinning(C: ResultsCollector):
    hits = grep(r"digest.*sha256|sha256.*digest|image.*digest", DEPLOY) if DEPLOY.exists() else []
    ok = bool(hits)
    C.add(ComplianceResult(
        control_id="CC8.1-D",
        framework="SOC2",
        category="CC8 — Change Management",
        title="Container images pinned by digest (not mutable :latest tag)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=(f"Image digest pinning at deploy.py:{hits[0][0]}"
                  if ok else "No digest pinning found — :latest tag may be used"),
        recommendation="Pin all container images to SHA256 digest for immutable deploys",
        severity="medium",
    ))


def test_cc8_1_pulumi_stack_config(C: ResultsCollector):
    pulumi_yamls = list((ROOT / "infra" / "gcp").glob("Pulumi*.yaml")) if (ROOT / "infra" / "gcp").exists() else []
    ok = bool(pulumi_yamls)
    C.add(ComplianceResult(
        control_id="CC8.1-E",
        framework="SOC2",
        category="CC8 — Change Management",
        title="Pulumi stack configuration files exist per deployment environment",
        status=Status.PASS if ok else Status.FAIL,
        evidence=f"Pulumi config files: {[f.name for f in pulumi_yamls]}"
                 if ok else "No Pulumi.yaml files found in infra/gcp/",
        severity="medium",
    ))
    assert ok


def test_cc8_1_requirements_pinned(C: ResultsCollector):
    content = read_file(REQS)
    lines = [l.strip() for l in content.splitlines() if l.strip() and not l.startswith("#")]
    pinned = [l for l in lines if ">=" in l or "==" in l]
    pct = len(pinned) / len(lines) * 100 if lines else 0
    ok = pct >= 70
    C.add(ComplianceResult(
        control_id="CC8.1-F",
        framework="SOC2",
        category="CC8 — Change Management",
        title="Dependencies version-pinned in requirements.txt",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"{len(pinned)}/{len(lines)} dependencies have version constraints ({pct:.0f}%)",
        recommendation="Use '==' for production pins or lock via pip-compile for reproducible builds",
        severity="low",
    ))
    assert ok


def test_cc8_1_gitignore_excludes_secrets(C: ResultsCollector):
    content = read_file(GITIGNORE)
    patterns = [p for p in (".env", "credentials/", "*.pem", "*.key", "secrets/")
                if p in content]
    ok = len(patterns) >= 2
    C.add(ComplianceResult(
        control_id="CC8.1-G",
        framework="SOC2",
        category="CC8 — Change Management",
        title=".gitignore excludes secret files (.env, credentials/, *.key)",
        status=Status.PASS if ok else Status.PARTIAL,
        evidence=f"Protected patterns in .gitignore: {patterns}"
                 if ok else f".gitignore may not protect all secret files; found: {patterns}",
        recommendation="Ensure .env, credentials/, *.pem, *.key are in .gitignore",
        severity="high",
    ))
    assert ok


def test_cc8_1_no_secrets_in_config_json(C: ResultsCollector):
    llm_cfg = ROOT / "config" / "llm.json"
    content = read_file(llm_cfg)
    import re
    # Real API key patterns: AIzaSy... (Gemini), sk-... (OpenAI), long hex strings
    secret_patterns = [r'AIzaSy[A-Za-z0-9_-]{30,}', r'sk-[A-Za-z0-9]{40,}',
                       r'"[0-9a-f]{40,}"']
    found_secrets = []
    for pat in secret_patterns:
        if re.search(pat, content):
            found_secrets.append(pat)
    ok = not found_secrets
    C.add(ComplianceResult(
        control_id="CC8.1-H",
        framework="SOC2",
        category="CC8 — Change Management",
        title="config/llm.json contains no hardcoded API keys or secrets",
        status=Status.PASS if ok else Status.FAIL,
        evidence="No hardcoded secrets detected in llm.json"
                 if ok else f"Possible secrets found (patterns: {found_secrets})",
        severity="critical",
    ))
    assert ok


def test_cc8_1_env_file_secrets_check(C: ResultsCollector):
    import subprocess as _sp
    env_file = ROOT / ".env"

    # The compliance risk is whether .env is GIT-TRACKED (committed), not whether it
    # exists on disk. Local dev environments legitimately keep .env for convenience.
    result = _sp.run(["git", "ls-files", ".env"], capture_output=True, text=True, cwd=ROOT)
    is_tracked = bool(result.stdout.strip())

    gitignore_content = read_file(ROOT / ".gitignore")
    is_gitignored = ".env" in gitignore_content

    if is_tracked:
        C.add(ComplianceResult(
            control_id="CC8.1-I",
            framework="SOC2",
            category="CC8 — Change Management",
            title=".env file not committed to repository (secrets protected by .gitignore)",
            status=Status.FAIL,
            evidence=".env is tracked by git — any secrets it contains are in version history.",
            recommendation="Run: git rm --cached .env && git commit -m 'remove .env from tracking'. "
                           "Rotate any secrets that were committed.",
            severity="critical",
        ))
        assert False, ".env is git-tracked"
    elif not is_gitignored:
        C.add(ComplianceResult(
            control_id="CC8.1-I",
            framework="SOC2",
            category="CC8 — Change Management",
            title=".env file not committed to repository (secrets protected by .gitignore)",
            status=Status.PARTIAL,
            evidence=".env exists on disk but is not git-tracked; however .env not found in .gitignore",
            recommendation="Add '.env' to .gitignore to prevent accidental future commits",
            severity="high",
        ))
    else:
        C.add(ComplianceResult(
            control_id="CC8.1-I",
            framework="SOC2",
            category="CC8 — Change Management",
            title=".env file not committed to repository (secrets protected by .gitignore)",
            status=Status.PASS,
            evidence=f".env {'exists locally' if env_file.exists() else 'absent'} "
                     f"and is gitignored — not committed to version control",
            severity="critical",
        ))


def test_cc8_1_credentials_dir_gitignored(C: ResultsCollector):
    gitignore_content = read_file(GITIGNORE)
    ok = "credentials/" in gitignore_content or "credentials" in gitignore_content
    C.add(ComplianceResult(
        control_id="CC8.1-J",
        framework="SOC2",
        category="CC8 — Change Management",
        title="credentials/ directory excluded from git via .gitignore",
        status=Status.PASS if ok else Status.FAIL,
        evidence="credentials/ in .gitignore" if ok
                 else "credentials/ not in .gitignore — OAuth tokens may be committed",
        recommendation="Add 'credentials/' to .gitignore",
        severity="critical",
    ))
    assert ok
