"""Tests for core/exit_contract.py — the exit-code contract system.

Every agent's exit code is a typed contract. These tests verify:
1. Known agents return the correct colour for each exit code
2. Unknown agents get a generic default
3. review_colour returns contract colour by default
4. orphan code -1 is recognised
"""

from __future__ import annotations

from core.exit_contract import (
    AGENT_EXIT_CONTRACTS,
    ORPHAN_REAP_CODE,
    ExitContract,
    contract_for,
    review_colour,
)


class TestExitContract:
    def test_infra_check_green(self):
        ec = contract_for("infra_check")
        assert ec.colour(0) == "green"
        assert ec.meaning(0).startswith("green")

    def test_infra_check_red(self):
        ec = contract_for("infra_check")
        assert ec.colour(1) == "red"

    def test_meter_trueup_green_partial(self):
        ec = contract_for("meter_trueup")
        assert ec.colour(0) == "green"

    def test_meter_trueup_red_all_failed(self):
        ec = contract_for("meter_trueup")
        assert ec.colour(2) == "red"

    def test_ppa_invoicing_green(self):
        ec = contract_for("ppa_invoicing")
        assert ec.colour(0) == "green"

    def test_ppa_invoicing_yellow_email(self):
        ec = contract_for("ppa_invoicing")
        assert ec.colour(2) == "yellow"
        assert ec.colour(3) == "yellow"

    def test_unknown_agent_gets_default(self):
        ec = contract_for("nonexistent_agent")
        assert ec.colour(0) == "green"
        assert ec.colour(1) == "red"

    def test_review_colour_contract_green(self):
        assert review_colour(0, agent_key="infra_check") == "green"

    def test_review_colour_contract_red(self):
        assert review_colour(1, agent_key="infra_check") == "red"

    def test_review_colour_contract_yellow(self):
        assert review_colour(2, agent_key="ppa_invoicing") == "yellow"

    def test_orphan_code_returns_red(self):
        ec = ExitContract(agent_key="test", codes={}, colour_map={})
        assert ec.colour(ORPHAN_REAP_CODE) == "red"

    def test_all_registered_agents_have_contracts(self):
        """Every AGENT_EXIT_CONTRACTS entry has codes and colour_map."""
        for key, ec in AGENT_EXIT_CONTRACTS.items():
            assert isinstance(ec, ExitContract)
            assert ec.agent_key == key
            assert len(ec.codes) > 0
            assert len(ec.colour_map) > 0
            # Every code must have a corresponding colour
            for code in ec.codes:
                assert code in ec.colour_map, (
                    f"{key}: code {code} has a meaning but no colour"
                )

    def test_contract_colour_includes_green(self):
        """Every agent must have at least one green code (success path)."""
        for key, ec in AGENT_EXIT_CONTRACTS.items():
            assert "green" in ec.colour_map.values(), (
                f"{key} has no green exit code"
            )

    def test_is_success(self):
        ec = contract_for("infra_check")
        assert ec.is_success(0) is True
        assert ec.is_success(1) is False


class TestReviewColourWithLLM:
    """LLM review path — tested with a fake client to avoid real API calls."""

    def test_review_colour_no_llm_falls_back_to_contract(self):
        """Without LLM client, review_colour returns contract colour."""
        assert review_colour(1, agent_key="infra_check") == "red"
        assert review_colour(2, agent_key="meter_trueup") == "red"
        assert review_colour(2, agent_key="ppa_invoicing") == "yellow"

    def test_review_colour_with_green_contract_skips_llm(self):
        """When contract says green, no LLM call is made even if client provided."""
        called = False

        class FakeLLM:
            def _call_text(self, system="", user=""):
                nonlocal called
                called = True
                return "red"

        result = review_colour(0, agent_key="infra_check", llm_client=FakeLLM())
        assert result == "green"
        assert called is False, "LLM should not be called for contract-green"