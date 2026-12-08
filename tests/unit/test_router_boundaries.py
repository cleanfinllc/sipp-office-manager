"""C-1 + C-3 — word-boundary keyword routing and confirmation token/phrase split.

C-1 (kimi-k3 C2): substring keyword routing matched "ap" inside "approve" and
"ar" inside "are", so "please approve the startup report" dispatched AR/AP
agents during an LLM outage. Keywords now match on boundaries (strict for
short tokens, leading-boundary for stems), and ties resolve to a single
deterministic winner.

C-3 (kimi-k3 C4): the multi-word CONFIRMATION_WORDS entries only ever worked
via whole-message equality. Split into tokens + phrases so "ok do it now" is
confirmed without classifying longer instructions as confirmations.
"""
from __future__ import annotations

import pytest

from core.router import (
    CONFIRMATION_PHRASES,
    CONFIRMATION_TOKENS,
    Router,
    is_confirmation_message,
)


@pytest.fixture()
def router(minimal_agent_config, unavailable_llm):
    return Router(unavailable_llm, minimal_agent_config)


# ── C-1: word-boundary keyword routing ──────────────────────────────────────

class TestKeywordBoundaries:
    def test_approve_does_not_route_ap_checker(self, router):
        """The 2026-06-12 failure shape: 'ap' inside 'approve' must not dispatch."""
        result = router.route("please approve the startup report")
        assert result["agents"] == []
        assert result["requires_clarification"] is True

    def test_are_does_not_route_ar_checker(self, router):
        result = router.route("how are the investors doing today")
        assert result["agents"] == []

    def test_standalone_ar_still_routes_ar_checker(self, router):
        result = router.route("run the AR check for Q1")
        assert "ar_checker" in result["agents"]

    def test_standalone_ap_still_routes_ap_checker(self, router):
        result = router.route("process the AP invoice inbox")
        assert "ap_checker" in result["agents"]

    def test_stem_keywords_still_match_inflections(self, router):
        # "invoic" is a stem — it must still hit "invoicing"
        result = router.route("run the monthly PPA invoicing pipeline")
        assert "ppa_invoicing" in result["agents"]

    def test_tie_breaks_to_single_deterministic_winner(self, router):
        result = router.route("run the ar and ap work")
        assert result["agents"] == ["ar_checker"], "tie must resolve to exactly one agent"

    def test_tie_winner_is_stable_across_calls(self, router):
        a = router.route("run the ar and ap work")
        b = router.route("run the ar and ap work")
        assert a["agents"] == b["agents"] == ["ar_checker"]

    def test_intent_to_agents_underscore_boundaries(self, router):
        assert router._intent_to_agents("run_ar_checker") == ["ar_checker"]
        assert router._intent_to_agents("ar_checker") == ["ar_checker"]
        # "approve_thing" must never fuzzy-match ar_checker/ap_checker
        assert router._intent_to_agents("approve_thing") == []


# ── C-3: confirmation tokens vs phrases ─────────────────────────────────────

class TestConfirmationPhrases:
    def test_tokens_are_single_words_only(self):
        for tok in CONFIRMATION_TOKENS:
            assert " " not in tok, f"token {tok!r} must be a single word"

    def test_phrases_are_multi_word(self):
        for phrase in CONFIRMATION_PHRASES:
            assert " " in phrase, f"phrase {phrase!r} must contain a space"

    def test_ok_do_it_now_is_confirmation(self):
        assert is_confirmation_message("ok do it now") is True

    def test_go_ahead_is_confirmation(self):
        assert is_confirmation_message("go ahead") is True

    def test_sounds_good_is_confirmation(self):
        assert is_confirmation_message("sounds good") is True

    def test_longer_instruction_with_phrase_is_not_confirmation(self):
        # "please do the ar check" contains the phrase "please do" but is an
        # instruction, not an acknowledgement
        assert is_confirmation_message("please do the ar check") is False

    @pytest.mark.parametrize("msg", [
        "yes, run the AR check for the last 3 months",
        "ok but please skip the email step",
        "sure, but only for Entity1 LLC",
        "go ahead and run all agents today",
    ])
    def test_long_messages_still_not_confirmed(self, msg):
        assert is_confirmation_message(msg) is False

    def test_negatives_still_not_confirmations(self):
        for msg in ("no", "nope", "nah", "maybe", "cancel", "stop"):
            assert is_confirmation_message(msg) is False

    def test_single_tokens_still_confirmed(self):
        for msg in ("yes", "ok", "sure", "thanks", "ok thanks"):
            assert is_confirmation_message(msg) is True
