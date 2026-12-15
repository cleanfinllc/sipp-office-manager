#!/usr/bin/env python3
"""parity.py — CLI parity audit for the autonomous orchestrator.

Checks that the scenarios' telemetry paths and agent configs match the
dashboard's actual behaviour. Reports mismatches as findings.

Usage:
    python3 -m tests.autonomous.orchestrator.parity --json
    python3 -m tests.autonomous.orchestrator.parity          # human-readable

Exit codes:
    0 — all checks pass (no findings or only low-severity findings)
    1 — medium or high findings
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))


AGENT_CONFIG_PATH = ROOT / "config" / "local" / "office-config.json"
SCENARIOS_DIR = ROOT / "tests" / "autonomous" / "scenarios"


Finding = dict  # {"id": str, "check": str, "severity": str, "detail": str}


def check_agent_config_keys(findings: list[Finding]) -> list[Finding]:
    """Check that every AGENT_EXIT_CONTRACTS key has a matching scenario."""
    from core.exit_contract import AGENT_EXIT_CONTRACTS

    scenario_ids = set()
    for yaml_file in SCENARIOS_DIR.glob("*.yaml"):
        scenario_ids.add(yaml_file.stem)

    for agent_key in AGENT_EXIT_CONTRACTS:
        if agent_key not in scenario_ids:
            findings.append({
                "id": f"PA-{len(findings) + 1}",
                "check": "agent_scenario_coverage",
                "severity": "medium",
                "detail": f"Agent '{agent_key}' has no matching scenario YAML",
            })
    return findings


def check_telemetry_paths(findings: list[Finding]) -> list[Finding]:
    """Verify telemetry paths in scenarios exist as known API endpoints."""
    import yaml

    known_paths = {
        "/api/runs", "/api/agents", "/api/llm", "/api/health",
        "/api/system/jobs", "/api/integrations/status",
        "/api/ap/inbox-triage", "/api/ap/invoices", "/api/ap/vendor",
        # vendor-map, /api/terms/<llc> and /api/storage/size are the routes
        # the dashboard MEASURABLY calls (browser network capture, 2026-08-19)
        # and match dashboard/blueprints/{ap,finance,om}.py. Their previous
        # spellings (/api/ap/vendors, /api/asset-terms/, /api/storage/sizing)
        # were never real endpoints — this set had drifted in lockstep with
        # the same wrong paths in the scenario yamls, so parity agreed with
        # itself while both were wrong.
        "/api/ap/vendor-map", "/api/ap/",
        "/api/ar", "/api/finance/dscr", "/api/finance/terms",
        "/api/finance/",
        "/api/terms/",
        "/api/om/incidents", "/api/om/",
        "/api/omf/",
        "/api/admin", "/api/admin/jobs", "/api/admin/users",
        "/api/overview/agents", "/api/overview/kpis",
        "/api/portfolio", "/api/chat", "/api/me/prompts",
        "/api/stats",
        "/api/auth/me",
        "/api/execute/",
        "/api/storage/scenarios", "/api/storage/size", "/api/storage/",
        "/",
    }

    for yaml_file in sorted(SCENARIOS_DIR.glob("*.yaml")):
        try:
            doc = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
        except Exception as exc:
            findings.append({
                "id": f"PA-{len(findings) + 1}",
                "check": "yaml_parse_error",
                "severity": "high",
                "detail": f"{yaml_file.name}: parse error: {exc}",
            })
            continue
        if not doc:
            continue
        telemetry = doc.get("telemetry", []) or []
        if isinstance(telemetry, dict):
            telemetry = [telemetry]
        for t in telemetry:
            path = t.get("path", "")
            if path and path not in known_paths:
                findings.append({
                    "id": f"PA-{len(findings) + 1}",
                    "check": "unknown_telemetry_path",
                    "severity": "low",
                    "detail": f"{yaml_file.name}: path '{path}' not in known_paths set",
                })

    return findings


def check_scenario_ids_unique(findings: list[Finding]) -> list[Finding]:
    """Check all scenario YAML files have unique IDs."""
    seen = {}
    for yaml_file in SCENARIOS_DIR.glob("*.yaml"):
        import yaml
        try:
            doc = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not doc:
            continue
        sid = doc.get("id", "")
        if sid in seen:
            findings.append({
                "id": f"PA-{len(findings) + 1}",
                "check": "duplicate_scenario_id",
                "severity": "high",
                "detail": f"ID '{sid}' in both {seen[sid]} and {yaml_file.name}",
            })
        seen[sid] = yaml_file.name
    return findings


_ALL_CHECKS = [
    check_agent_config_keys,
    check_telemetry_paths,
    check_scenario_ids_unique,
]


def run_all(findings: list[Finding] | None = None) -> list[Finding]:
    if findings is None:
        findings = []
    for check in _ALL_CHECKS:
        findings = check(findings)
    return findings


def main() -> int:
    p = argparse.ArgumentParser(description="CLI parity audit for autonomous orchestrator")
    p.add_argument("--json", action="store_true", help="Output findings as JSON")
    p.add_argument("--quiet", action="store_true", help="Suppress human-readable output")
    args = p.parse_args()

    findings = run_all()

    if args.json:
        print(json.dumps(findings, indent=2))
    elif not args.quiet:
        if not findings:
            print("All parity checks passed.")
        else:
            severities = {}
            for f in findings:
                severities.setdefault(f["severity"], []).append(f)
            for sev in ("high", "medium", "low"):
                for f in severities.get(sev, []):
                    print(f"  [{sev.upper():>6}] {f['check']}: {f['detail']}")
            print(f"\n{len(findings)} finding(s) total")

    max_severity = 0
    for f in findings:
        if f["severity"] == "high":
            max_severity = 2
        elif f["severity"] == "medium" and max_severity < 2:
            max_severity = 1
    return 0 if max_severity < 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())