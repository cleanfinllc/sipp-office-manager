"""C-2 — CLI confidence floor + --yes gate on low-confidence LLM routing.

kimi-k3 C1: the dashboard blocks low-confidence agent execution, but the CLI
would still auto-run an LLM routing at any confidence. The gate must:
  - refuse (return a message) an LLM-sourced routing below the floor (0.5)
    when --yes is NOT passed,
  - allow it with --yes,
  - never gate direct agent keys, keyword fallback, --dry-run, or empty
    agent lists.
"""
from __future__ import annotations

from office_manager import _confidence_gate_violation


def _routing(confidence: float, source: str = "llm", agents=None):
    return {"agents": agents if agents is not None else ["ar_checker"],
            "confidence": confidence, "source": source}


class TestConfidenceGate:
    def test_low_confidence_llm_routing_is_refused(self):
        msg = _confidence_gate_violation(_routing(0.35), yes=False, dry_run=False)
        assert msg is not None
        assert "--yes" in msg
        assert "50%" in msg

    def test_yes_bypasses_the_floor(self):
        assert _confidence_gate_violation(_routing(0.35), yes=True, dry_run=False) is None

    def test_dry_run_never_gated(self):
        assert _confidence_gate_violation(_routing(0.35), yes=False, dry_run=True) is None

    def test_high_confidence_llm_routing_allowed(self):
        assert _confidence_gate_violation(_routing(0.9), yes=False, dry_run=False) is None

    def test_direct_agent_key_never_gated(self):
        assert _confidence_gate_violation(
            _routing(1.0, source="direct"), yes=False, dry_run=False) is None

    def test_keyword_fallback_never_gated(self):
        assert _confidence_gate_violation(
            _routing(0.55, source="keyword"), yes=False, dry_run=False) is None

    def test_empty_agent_list_never_gated(self):
        assert _confidence_gate_violation(
            _routing(0.1, agents=[]), yes=False, dry_run=False) is None

    def test_env_floor_is_respected(self, monkeypatch):
        monkeypatch.setenv("SIPP_ROUTING_CONFIDENCE_FLOOR", "0.8")
        assert _confidence_gate_violation(_routing(0.6), yes=False, dry_run=False) is not None
        assert _confidence_gate_violation(_routing(0.9), yes=False, dry_run=False) is None
