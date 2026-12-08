"""
Unit tests for the LLM call audit capture in core/llm_client.py —
_last_intent_audit / _last_review_audit are what Router / Supervisor read to
persist the exact prompt/response behind a routing or review decision (see
core/llm_audit.py). No network calls: the backend is mocked so these run
without a GEMINI_API_KEY.

Reasoning for classify_intent is captured via a SEPARATE call
(_explain_intent) made AFTER the intent is already decided, not by adding a
field to the classification schema — that was tried first and reverted:
adding a "reasoning" field to _call_structured's response schema measurably
shifted real classifications on borderline requests when verified against
the live Gemini API. _explain_intent explains an already-decided intent, so
it cannot influence which intent is chosen.
"""
from unittest.mock import MagicMock

import pytest

from core.llm_client import LLMClient


def _bare_client():
    """A minimal LLMClient with a mocked backend, bypassing __init__ (which
    would otherwise require a real API key to construct _GeminiBackend)."""
    client = LLMClient.__new__(LLMClient)
    client._last_intent_audit = None
    client._last_review_audit = None
    client._backend = MagicMock()
    client._backend.model = "gemini-2.5-flash"
    client._backend.is_gemini = True
    # Task lookups resolve to the same mock, so audit tests stay about the audit.
    from core.llm_client import LLMConfig
    client.config = LLMConfig()
    client._task_backends = {"routing": client._backend, "review": client._backend}
    return client


# ── _explain_intent ───────────────────────────────────────────────────────────

class TestExplainIntent:
    def test_returns_stripped_backend_text(self):
        client = _bare_client()
        client._backend.generate_text.return_value = "  because the user asked to run it  "
        result = client._explain_intent("run the AR check", "run_ar_checker")
        assert result == "because the user asked to run it"

    def test_never_raises_returns_empty_string_on_backend_failure(self):
        client = _bare_client()
        client._backend.generate_text.side_effect = RuntimeError("network error")
        result = client._explain_intent("run the AR check", "run_ar_checker")
        assert result == ""

    def test_does_not_touch_the_decision(self):
        # _explain_intent takes the already-decided intent as an argument —
        # it has no return path that could feed back into routing.
        client = _bare_client()
        client._backend.generate_text.return_value = "some explanation"
        result = client._explain_intent("any request text", "ae_live")
        assert result == "some explanation"
        call_kwargs = client._backend.generate_text.call_args.kwargs
        assert "ae_live" in call_kwargs["system"]


# ── classify_intent() audit capture ──────────────────────────────────────────

class TestClassifyIntentAudit:
    def test_success_populates_last_intent_audit(self):
        client = _bare_client()
        client._orchestrator_model = lambda: None
        client._call_structured = MagicMock(return_value="run_ar_checker")
        client._explain_intent = MagicMock(return_value="because the user asked to run it")
        result = client.classify_intent("run the AR check")
        assert result == "run_ar_checker"
        audit = client._last_intent_audit
        assert audit["reasoning"] == "because the user asked to run it"
        assert audit["raw_response"] == "run_ar_checker"
        assert audit["source"] == "structured"
        assert audit["error"] is None
        assert audit["latency_ms"] >= 0
        assert "run the AR check" in audit["prompt"]
        # The explain call is told what was already decided, not the other way round.
        client._explain_intent.assert_called_once_with("run the AR check", "run_ar_checker", task="routing")

    def test_structured_failure_falls_back_to_text_and_records_error(self):
        client = _bare_client()
        client._orchestrator_model = lambda: None
        client._call_structured = MagicMock(side_effect=ValueError("bad schema"))
        client._call_text = MagicMock(return_value="run_ar_checker")
        client._explain_intent = MagicMock(return_value="")
        result = client.classify_intent("run the AR check")
        assert result == "run_ar_checker"
        # First the failed structured attempt is recorded...
        # ...then overwritten by the text-fallback attempt (the one that actually produced the answer).
        assert client._last_intent_audit["source"] == "text_fallback"
        assert client._last_intent_audit["error"] is None

    def test_cold_confirmation_resets_stale_audit(self):
        client = _bare_client()
        client._last_intent_audit = {"stale": "from a previous unrelated call"}
        result = client.classify_intent("yes")
        assert result == "confirmation"
        assert client._last_intent_audit is None

    def test_confirmation_with_no_prior_substantive_turn_resets_audit(self):
        client = _bare_client()
        client._last_intent_audit = {"stale": "from a previous unrelated call"}
        result = client.classify_intent("ok", history=[{"role": "user", "content": "yes"}])
        assert result == "confirmation"
        assert client._last_intent_audit is None

    def test_decision_call_schema_is_unchanged_from_baseline(self):
        # Regression guard: classify_intent's actual decision must go through
        # the original bare-enum _call_structured, never a reasoning-augmented
        # variant — that's what caused real misclassifications (see module docstring).
        client = _bare_client()
        client._orchestrator_model = lambda: None
        client._call_structured = MagicMock(return_value="analyze_financials")
        client._explain_intent = MagicMock(return_value="")
        client.classify_intent("What are the O&M costs for Q1?")
        client._call_structured.assert_called_once()
        _, kwargs = client._call_structured.call_args
        assert "response_schema" not in kwargs  # no schema param — same call shape as always


# ── review_output() audit capture ────────────────────────────────────────────

class TestReviewOutputAudit:
    def test_success_populates_last_review_audit(self):
        client = _bare_client()
        client._call_json = MagicMock(return_value={"approved": True, "notes": "looks fine"})
        result = client.review_output("some agent output")
        assert result == {"approved": True, "notes": "looks fine"}
        audit = client._last_review_audit
        assert audit["error"] is None
        assert "some agent output" in audit["prompt"]
        assert "looks fine" in audit["raw_response"]
        assert audit["latency_ms"] >= 0

    def test_failure_populates_audit_and_reraises(self):
        client = _bare_client()
        client._call_json = MagicMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            client.review_output("some agent output")
        audit = client._last_review_audit
        assert audit["error"] == "boom"
        assert audit["raw_response"] is None

    def test_stale_audit_not_persisted_after_pre_call_failure(self):
        """A stale audit from a PRIOR successful run must never be persisted
        under a new run_id when review_output throws. review_output resets
        _last_review_audit at entry, so Supervisor._save_llm_audit's failure
        path (Line that reads _last_review_audit) can only ever see the
        CURRENT run's audit — never a leftover from an earlier run."""
        client = _bare_client()

        # Run 1 succeeds and populates the audit.
        client._call_json = MagicMock(return_value={"approved": True, "notes": "ok"})
        client.review_output("first run output")
        assert client._last_review_audit is not None

        # Poison with stale data, as if a PRIOR run's audit were still set when
        # review_output is re-entered.
        client._last_review_audit = {"stale": "from the first run", "prompt": "OLD"}

        # Run 2 throws during the LLM call. The failure path must record the
        # CURRENT run's failed call, not the stale audit.
        client._call_json = MagicMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            client.review_output("second run output")

        assert client._last_review_audit["error"] == "boom"
        assert "stale" not in client._last_review_audit
        assert client._last_review_audit["prompt"] != "OLD"  # not the stale prompt
        assert "second run output" in client._last_review_audit["prompt"]
