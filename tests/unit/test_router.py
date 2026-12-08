"""
Unit tests for core/router.py — confirmation detection, keyword fallback,
intent mapping, and schedule routing.
"""
import pytest
from core.router import (
    Router,
    is_confirmation_message,
    CONFIRMATION_WORDS,
    KEYWORD_MAP,
)


# ── is_confirmation_message ───────────────────────────────────────────────────

class TestConfirmationDetection:
    @pytest.mark.parametrize("msg", [
        "yes", "Yes", "YES", "y", "ok", "okay", "sure", "yep", "yeah",
        "go ahead", "please do", "sounds good", "confirmed", "affirmative",
        "ok do it", "yes please", "k", "kk",
    ])
    def test_known_confirmation_words(self, msg):
        assert is_confirmation_message(msg) is True

    @pytest.mark.parametrize("msg", [
        "yes, run the AR check for the last 3 months",
        "ok but please skip the email step",
        "sure, but only for Entity1 LLC",
        "go ahead and run all agents today",
    ])
    def test_long_messages_not_confirmed(self, msg):
        # More than 3 words → not a confirmation even if it starts with one
        assert is_confirmation_message(msg) is False

    @pytest.mark.parametrize("msg", [
        "no", "nope", "nah", "maybe", "cancel", "stop",
    ])
    def test_negatives_not_confirmations(self, msg):
        assert is_confirmation_message(msg) is False

    def test_empty_string_not_confirmation(self):
        assert is_confirmation_message("") is False

    def test_none_equivalent_empty_is_false(self):
        # Edge: whitespace only
        assert is_confirmation_message("   ") is False

    def test_trailing_punctuation_stripped(self):
        assert is_confirmation_message("yes!") is True
        assert is_confirmation_message("ok.") is True

    def test_short_phrase_with_confirmation_word(self):
        # ≤3 words containing a confirmation word → True
        assert is_confirmation_message("yes please") is True
        assert is_confirmation_message("ok thanks") is True

    def test_confirmation_words_set_not_empty(self):
        assert len(CONFIRMATION_WORDS) >= 10


# ── KEYWORD_MAP completeness ──────────────────────────────────────────────────

class TestKeywordMap:
    def test_all_expected_agents_present(self):
        expected = {"ar_checker", "ap_checker", "om_manager", "ppa_invoicing",
                    "cash_management", "bank_downloader", "file_renamer", "ae_live"}
        assert expected.issubset(set(KEYWORD_MAP.keys()))

    def test_each_agent_has_keywords(self):
        for agent, keywords in KEYWORD_MAP.items():
            assert len(keywords) >= 3, f"{agent} has too few keywords"

    def test_keywords_are_lowercase(self):
        for agent, keywords in KEYWORD_MAP.items():
            for kw in keywords:
                assert kw == kw.lower(), f"{agent}: '{kw}' is not lowercase"


# ── Router._keyword_route ────────────────────────────────────────────────────

class TestKeywordRoute:
    @pytest.fixture()
    def router(self, minimal_agent_config, unavailable_llm):
        return Router(unavailable_llm, minimal_agent_config)

    def test_ar_keywords_route_to_ar_checker(self, router):
        result = router.route("run the AR check for Q1")
        assert "ar_checker" in result["agents"]
        assert result["source"] == "keyword"

    def test_ap_keywords_route_to_ap_checker(self, router):
        result = router.route("process the AP invoice inbox")
        assert "ap_checker" in result["agents"]

    def test_om_keywords_route_to_om_manager(self, router):
        result = router.route("check the O&M dispatch queue")
        assert "om_manager" in result["agents"]

    def test_ae_live_keyword_sets_intent(self, router):
        result = router.route("check the current inverter alerts right now")
        assert result["intent"] == "ae_live"
        assert result["agents"] == []   # ae_live is not an agent key

    def test_no_match_returns_clarification(self, router):
        result = router.route("what is the weather today in San Francisco")
        assert result["agents"] == []
        assert result["requires_clarification"] is True
        assert result["confidence"] == 0.0

    def test_confidence_scales_with_score(self, router):
        # "accounts receivable reconcil invoice check qbo" → lots of AR keywords
        result = router.route("accounts receivable reconcil invoice check qbo quickbooks")
        assert result["confidence"] > 0.5

    def test_llm_unavailable_falls_back_to_keyword(self, router):
        result = router.route("run the AR check")
        assert result["source"] == "keyword"

    def test_ppa_invoicing_keyword(self, router):
        result = router.route("run the monthly PPA invoicing pipeline")
        assert "ppa_invoicing" in result["agents"]

    def test_cash_management_keyword(self, router):
        result = router.route("run the cash balance analysis for the 25th")
        assert "cash_management" in result["agents"]

    def test_bank_downloader_keyword(self, router):
        result = router.route("download bank statements")
        assert "bank_downloader" in result["agents"]


# ── Router with LLM available ─────────────────────────────────────────────────

class TestRouterWithLLM:
    @pytest.fixture()
    def router(self, minimal_agent_config, mock_llm):
        return Router(mock_llm, minimal_agent_config)

    def test_llm_route_used_when_available(self, router, mock_llm):
        mock_llm.classify_intent.return_value = "ar_checker"
        result = router.route("do the AR reconciliation")
        assert result["source"] == "llm"
        assert "ar_checker" in result["agents"]

    def test_rag_save_skipped_for_confirmations(self, router, mock_llm):
        router.route("yes")
        mock_llm.save_routing_example.assert_not_called()

    def test_rag_save_skipped_for_short_messages(self, router, mock_llm):
        router.route("run ar")  # only 2 words
        mock_llm.save_routing_example.assert_not_called()

    def test_rag_save_called_for_long_requests(self, router, mock_llm):
        router.route("please run the AR check for the last 3 months")
        mock_llm.save_routing_example.assert_called_once()

    def test_llm_failure_falls_back_to_keyword(self, router, mock_llm):
        mock_llm.classify_intent.side_effect = RuntimeError("timeout")
        result = router.route("run the AR check")
        assert result["source"] == "keyword"

    def test_data_question_intent_returns_no_agents(self, router, mock_llm):
        mock_llm.classify_intent.return_value = "analyze_revenue"
        result = router.route("what was PPA revenue in January?")
        assert result["agents"] == []

    def test_ae_live_intent_returns_no_agents(self, router, mock_llm):
        mock_llm.classify_intent.return_value = "ae_live"
        result = router.route("what is the current capacity factor at Entity1?")
        assert result["agents"] == []


# ── Router LLM audit propagation ──────────────────────────────────────────────

class TestRouterLLMAudit:
    """route() must surface classify_intent's audit trail (prompt/response/
    reasoning) so office_manager.py can persist it via core.llm_audit — see
    core/llm_client.py's _last_intent_audit."""

    @pytest.fixture()
    def router(self, minimal_agent_config, mock_llm):
        return Router(mock_llm, minimal_agent_config)

    def test_llm_path_propagates_reasoning_and_audit(self, router, mock_llm):
        mock_llm.classify_intent.return_value = "ar_checker"
        mock_llm._last_intent_audit = {
            "model": "gemini-2.5-flash", "prompt": "...",
            "reasoning": "user asked to run the AR check",
            "raw_response": "{}", "latency_ms": 42, "source": "structured", "error": None,
        }
        result = router.route("do the AR reconciliation")
        assert result["reasoning"] == "user asked to run the AR check"
        assert result["llm_audit"]["latency_ms"] == 42

    def test_llm_audit_none_when_classify_intent_has_none(self, router, mock_llm):
        mock_llm.classify_intent.return_value = "confirmation"
        mock_llm._last_intent_audit = None
        result = router.route("yes it's fine go run it")
        assert result["llm_audit"] is None
        assert result["reasoning"] == ""

    def test_keyword_fallback_has_no_llm_audit(self, minimal_agent_config, unavailable_llm):
        router = Router(unavailable_llm, minimal_agent_config)
        result = router.route("run the AR check")
        assert result.get("llm_audit") is None


# ── Router.route_by_schedule ──────────────────────────────────────────────────

class TestScheduleRouting:
    @pytest.fixture()
    def router(self, minimal_agent_config, unavailable_llm):
        return Router(unavailable_llm, minimal_agent_config)

    def test_daily_agent_triggered_at_correct_hour(self, router):
        # om_manager: daily at 7
        triggered = router.route_by_schedule(day_of_month=15, hour=7)
        assert "om_manager" in triggered

    def test_daily_agent_not_triggered_at_wrong_hour(self, router):
        triggered = router.route_by_schedule(day_of_month=15, hour=6)
        assert "om_manager" not in triggered

    def test_monthly_agent_triggered_on_correct_day(self, router):
        # ppa_invoicing: day_of_month=2 at 9
        triggered = router.route_by_schedule(day_of_month=2, hour=9)
        assert "ppa_invoicing" in triggered

    def test_monthly_agent_not_triggered_on_wrong_day(self, router):
        triggered = router.route_by_schedule(day_of_month=3, hour=9)
        assert "ppa_invoicing" not in triggered

    def test_weekly_agent_triggered_on_correct_day_of_week(self, router):
        # ar_checker: tuesday at 8
        triggered = router.route_by_schedule(
            day_of_month=15, hour=8, day_of_week="tuesday"
        )
        assert "ar_checker" in triggered

    def test_weekly_agent_not_triggered_on_wrong_day(self, router):
        triggered = router.route_by_schedule(
            day_of_month=15, hour=8, day_of_week="wednesday"
        )
        assert "ar_checker" not in triggered

    def test_returns_list(self, router):
        result = router.route_by_schedule(1, 0)
        assert isinstance(result, list)


# ── Router.get_monthly_workflow ───────────────────────────────────────────────

class TestMonthlyWorkflow:
    def test_returns_four_steps(self, minimal_agent_config, unavailable_llm):
        router = Router(unavailable_llm, minimal_agent_config)
        steps = router.get_monthly_workflow()
        assert len(steps) == 4

    def test_steps_are_ordered(self, minimal_agent_config, unavailable_llm):
        router = Router(unavailable_llm, minimal_agent_config)
        steps = router.get_monthly_workflow()
        assert [s["step"] for s in steps] == [1, 2, 3, 4]

    def test_ppa_invoicing_is_first(self, minimal_agent_config, unavailable_llm):
        router = Router(unavailable_llm, minimal_agent_config)
        steps = router.get_monthly_workflow()
        assert steps[0]["agent"] == "ppa_invoicing"


class TestNonImperativeSuppression:
    """Regression for 2026-06-12: with the LLM down, keyword fallback routed
    'list the 8 LLCs'-style data questions to om_manager and ran the real
    pipeline 9 times (9 monitoring emails). Non-imperative requests must
    never dispatch agents from keyword fallback."""

    @pytest.fixture
    def router(self):
        agents = {"om_manager": {"name": "O&M Manager"},
                  "ar_checker": {"name": "AR Checker"}}
        return Router(llm_client=None, agent_registry=agents)

    @pytest.mark.parametrize("phrase", [
        "list all the 8 LLCs",
        "list the 8 project llcs",
        "what are the 8 project company llcs",
        "which solar project had incidents last week",
    ])
    def test_data_questions_never_dispatch_agents(self, router, phrase):
        result = router.route(phrase)
        assert result["agents"] == []
        assert result["requires_clarification"] is True

    def test_imperative_still_dispatches(self, router):
        assert router.route("run the o&m dispatch")["agents"] == ["om_manager"]
