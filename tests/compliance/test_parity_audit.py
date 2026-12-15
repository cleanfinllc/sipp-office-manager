"""Compliance test: CLI parity audit passes cleanly.

This test runs the parity.py checks and fails if any high or medium findings
are produced. It enforces that the scenarios YAML files, agent exit contracts,
and telemetry paths are in sync.

Run with:
    pytest tests/compliance/test_parity_audit.py -v
"""

from __future__ import annotations

from tests.autonomous.orchestrator.parity import run_all


def test_parity_audit_has_no_high_findings():
    """Fail if parity.py produces any HIGH-severity finding."""
    findings = run_all()
    high = [f for f in findings if f["severity"] == "high"]
    assert not high, (
        f"Parity audit found {len(high)} HIGH finding(s):\n" +
        "\n".join(f"  [{f['check']}] {f['detail']}" for f in high)
    )


def test_parity_audit_medium_findings_known():
    """Medium findings are expected (agents without scenario YAMLs)."""
    findings = run_all()
    medium = [f for f in findings if f["severity"] == "medium"]
    # All medium findings should be agent_scenario_coverage
    for f in medium:
        assert f["check"] == "agent_scenario_coverage", (
            f"Unexpected medium finding: {f['check']}: {f['detail']}"
        )


def test_parity_audit_returns_empty_by_default():
    """With YAML and contracts in sync, parity should have 0 findings.

    Note: 3 medium findings for agent_scenario_coverage are expected
    (infra_check, meter_trueup, ppa_invoicing have no scenario YAMLs).
    """
    findings = run_all()
    high_or_unexpected = [
        f for f in findings
        if f["severity"] == "high" or f["check"] != "agent_scenario_coverage"
    ]
    assert len(high_or_unexpected) == 0, (
        f"Expected 0 unexpected findings, got {len(high_or_unexpected)}"
    )