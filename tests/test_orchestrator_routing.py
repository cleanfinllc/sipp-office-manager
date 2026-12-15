"""
Eval harness for orchestrator intent routing (Phase 28 — Stage 2).

Covers:
  - Confirmation re-targeting ("ok", "yes" after substantive turn)
  - Combined fleet-health queries → ae_live
  - Phase 27 regression cases (Tests 1-6)
  - Keyword-only offline cases

Run:
  pytest tests/test_orchestrator_routing.py -v
  pytest tests/test_orchestrator_routing.py -v --model gemini-2.5-flash  # specific model
"""

from __future__ import annotations

import os
import pytest

# Values that mean "no usable key" — a real Gemini call with any of these
# returns 400 API_KEY_INVALID, so LLM-dependent tests skip instead of failing.
PLACEHOLDER_GEMINI_KEYS = frozenset({
    "", "test", "test-key", "test-key-for-unit-tests", "dummy", "CHANGE_ME",
})


# ── Eval cases: (message, history, expected_intent) ──────────────────────────

EVAL_CASES = [
    # ── Phase 27 regression (Tests 1-6) ──────────────────────────────────
    {
        "id": "P27-T1",
        "message": "Run the AR check",
        "history": None,
        "expected": "run_ar_checker",
    },
    {
        "id": "P27-T2",
        "message": "What was PPA revenue in January?",
        "history": None,
        "expected": "analyze_financials",
    },
    {
        "id": "P27-T3",
        "message": "Show me all open O&M tickets and underperforming inverters across the fleet",
        "history": None,
        "expected": "ae_live",
    },
    {
        "id": "P27-T4",
        "message": "List all invoices for Entity5",
        "history": None,
        "expected": "analyze_financials",
    },
    {
        "id": "P27-T5",
        "message": "What are the O&M costs for Q1?",
        "history": None,
        "expected": "analyze_financials",
    },
    {
        "id": "P27-T6",
        "message": "Run the weekly O&M report",
        "history": None,
        "expected": "run_om_manager",
    },

    # ── Confirmation re-targeting ────────────────────────────────────────
    {
        "id": "CONF-1",
        "message": "ok",
        "history": [
            {"role": "user", "content": "What was PPA revenue in January?"},
            {"role": "assistant", "content": "Let me look that up..."},
        ],
        "expected": "analyze_financials",
    },
    {
        "id": "CONF-2",
        "message": "yes go ahead",
        "history": [
            {"role": "user", "content": "Run the AP checker"},
            {"role": "assistant", "content": "I'll run the AP checker. Proceed?"},
        ],
        "expected": "run_ap_checker",
    },
    {
        "id": "CONF-3",
        "message": "ok",
        "history": None,
        "expected": "confirmation",
    },

    # ── ae_live vs analyze_om disambiguation ─────────────────────────────
    {
        "id": "AELIVE-1",
        "message": "find open tickets and underperforming inverters",
        "history": None,
        "expected": "ae_live",
    },
    {
        "id": "AELIVE-2",
        "message": "give me a summary of outstanding issues across all sites",
        "history": None,
        "expected": "ae_live",
    },
    {
        "id": "AELIVE-3",
        "message": "What's the current output of the Entity5 inverter?",
        "history": None,
        "expected": "ae_live",
    },
    {
        "id": "AELIVE-4",
        "message": "How many incidents were reported last month?",
        "history": None,
        "expected": "analyze_om",
    },

    # ── analyze_financials vs run_* disambiguation ───────────────────────
    {
        "id": "FIN-1",
        "message": "What are the outstanding invoices?",
        "history": None,
        "expected": "analyze_financials",
    },
    {
        "id": "FIN-2",
        "message": "Show me the cash position",
        "history": None,
        "expected": "analyze_financials",
    },

    # ── Other agent triggers ─────────────────────────────────────────────
    {
        "id": "AGENT-1",
        "message": "Download the bank statements",
        "history": None,
        "expected": "run_bank_downloader",
    },
    {
        "id": "AGENT-2",
        "message": "Send this month's PPA invoices",
        "history": None,
        "expected": "run_invoicing",
    },
    {
        "id": "AGENT-3",
        "message": "Rename these PDF files",
        "history": None,
        "expected": "run_file_renamer",
    },
    {
        "id": "AGENT-4",
        "message": "Run the cash management analysis",
        "history": None,
        "expected": "run_cash_management",
    },

    # ── Warehouse ────────────────────────────────────────────────────────
    {
        "id": "WH-1",
        "message": "Build the data warehouse",
        "history": None,
        "expected": "warehouse",
    },
]


# ── Minimal agent registry for keyword tests ────────────────────────────────

_MIN_REGISTRY = {
    "ar_checker": {"name": "AR Checker"},
    "ap_checker": {"name": "AP Checker"},
    "om_manager": {"name": "OM Manager"},
    "ae_live": {"name": "AE Live"},
    "cash_management": {"name": "Cash Management"},
    "ppa_invoicing": {"name": "PPA Invoicing"},
    "bank_downloader": {"name": "Bank Downloader"},
    "file_renamer": {"name": "File Renamer"},
}


# ── Keyword-only offline tests (no LLM needed) ──────────────────────────────

def test_keyword_fallback_ar():
    """Keyword router includes ar_checker for imperative AR requests."""
    from core.router import Router
    router = Router(llm_client=None, agent_registry=_MIN_REGISTRY)
    result = router._keyword_route("run the ar report and reconcile deposits")
    assert "ar_checker" in result["agents"], f"Expected ar_checker in agents, got {result}"


def test_keyword_fallback_suppresses_non_imperative():
    """Without the LLM, a bare AR *question* must not dispatch an agent.

    Router._is_imperative gates keyword routing so a data question never
    triggers a side-effectful pipeline run when the LLM router is unavailable.
    """
    from core.router import Router
    router = Router(llm_client=None, agent_registry=_MIN_REGISTRY)
    result = router._keyword_route("ar report reconcile deposits")
    assert result["agents"] == []
    assert result["requires_clarification"] is True


def test_keyword_fallback_ap():
    """Keyword router includes ap_checker for AP-related queries."""
    from core.router import Router
    router = Router(llm_client=None, agent_registry=_MIN_REGISTRY)
    result = router._keyword_route("ap check payable invoice")
    assert "ap_checker" in result["agents"], f"Expected ap_checker in agents, got {result}"


def test_keyword_fallback_om():
    """Keyword router correctly maps O&M-related queries."""
    from core.router import Router
    router = Router(llm_client=None, agent_registry=_MIN_REGISTRY)
    result = router._keyword_route("dispatch a vendor for maintenance")
    assert result["agents"] == ["om_manager"], f"Expected om_manager, got {result}"


def test_keyword_fallback_ae_live():
    """Keyword router matches ae_live for live monitoring queries."""
    from core.router import Router
    router = Router(llm_client=None, agent_registry=_MIN_REGISTRY)
    result = router._keyword_route("check current inverter output")
    # ae_live is a special case — may appear in intent but not agents list
    assert "ae_live" in result.get("intent", "") or "ae_live" in result["agents"], \
        f"Expected ae_live, got {result}"


# ── Confirmation detection (offline) ────────────────────────────────────────

def test_confirmation_detection():
    """is_confirmation_message correctly identifies confirmations."""
    from core.router import is_confirmation_message
    assert is_confirmation_message("ok")
    assert is_confirmation_message("yes")
    assert is_confirmation_message("go ahead")
    assert is_confirmation_message("sure")
    assert not is_confirmation_message("What was PPA revenue?")
    assert not is_confirmation_message("Run the AR check")


# ── Structured output path (requires API key) ──────────────────────────────

@pytest.fixture
def llm_client():
    """Create an LLMClient if a real API key is available, else skip."""
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if api_key in PLACEHOLDER_GEMINI_KEYS:
        pytest.skip("Real GEMINI_API_KEY not set — skipping LLM-dependent tests")
    from core.llm_client import LLMClient
    return LLMClient()


def _get_eval_model(request):
    """Get model override from --model flag, or None for default."""
    return request.config.getoption("--model", default=None)


@pytest.mark.parametrize("case", EVAL_CASES, ids=lambda c: c["id"])
def test_classify_intent_eval(case, llm_client, request):
    """Run each eval case through classify_intent and check the result."""
    model = _get_eval_model(request)
    # If a model override is specified, temporarily patch _orchestrator_model
    if model:
        original = llm_client._orchestrator_model
        llm_client._orchestrator_model = lambda: model

    try:
        result = llm_client.classify_intent(case["message"], history=case["history"])
    finally:
        if model:
            llm_client._orchestrator_model = original

    assert result == case["expected"], (
        f"{case['id']}: expected '{case['expected']}', got '{result}' "
        f"for message: '{case['message'][:60]}...' "
        f"(model={model or 'default'})"
    )


# ── Structured output unit tests ────────────────────────────────────────────

def test_intent_categories_list_complete():
    """Verify _INTENT_CATEGORIES covers all known intents."""
    from core.llm_client import LLMClient
    expected = {
        "run_ar_checker", "run_ap_checker", "run_om_manager", "run_invoicing",
        "run_cash_management", "run_bank_downloader", "run_file_renamer",
        "analyze_financials", "analyze_om", "ae_live", "warehouse", "confirmation",
        "lookup_invoice", "site_performance", "ticket_status", "orchestrate",
    }
    assert set(LLMClient._INTENT_CATEGORIES) == expected


def test_make_backend_gemini():
    """_make_backend returns GeminiBackend for gemini-* models."""
    from core.llm_client import LLMClient, LLMConfig
    # Skip if no API key
    if not os.environ.get("GEMINI_API_KEY"):
        pytest.skip("GEMINI_API_KEY not set")
    config = LLMConfig(gemini_api_key=os.environ["GEMINI_API_KEY"])
    client = LLMClient(config=config)
    backend = client._make_backend("gemini-2.5-flash")
    assert getattr(backend, 'is_gemini', False) is True


def test_call_structured_returns_string():
    """_call_structured returns a string from _INTENT_CATEGORIES."""
    if not os.environ.get("GEMINI_API_KEY"):
        pytest.skip("GEMINI_API_KEY not set")
    from core.llm_client import LLMClient
    client = LLMClient()
    result = client._call_structured(
        system="Classify: is this about financials or O&M?",
        user="What was PPA revenue in January?",
        model_override="gemini-2.5-flash",
    )
    assert isinstance(result, str)
    assert result in client._INTENT_CATEGORIES