"""
Unit tests for core/llm_audit.py — the sole writer for llm_audit_log.
"""
from unittest.mock import MagicMock, patch

from core.llm_audit import (
    log_llm_audit, _redact, _truncate_head_tail,
    PROMPT_MAX_CHARS, RESPONSE_MAX_CHARS,
)


def _mock_conn(returned_id=7):
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.execute.return_value.fetchone.return_value = {"id": returned_id}
    return conn


class TestLogLlmAudit:
    @patch("core.llm_audit.get_connection")
    def test_writes_row_linked_to_run_id(self, mock_get_conn):
        mock_get_conn.return_value = _mock_conn()
        result = log_llm_audit(
            call_site="supervisor.review_output", model="gemini-2.5-flash",
            prompt="p", response="r", latency_ms=10, run_id=5,
        )
        assert result == 7
        sql = mock_get_conn.return_value.execute.call_args[0][0]
        assert "llm_audit_log" in sql

    @patch("core.llm_audit.get_connection")
    def test_writes_row_linked_to_routing_log_id(self, mock_get_conn):
        mock_get_conn.return_value = _mock_conn()
        result = log_llm_audit(
            call_site="router.classify_intent", model=None, prompt=None,
            response=None, latency_ms=None, routing_log_id=9,
        )
        assert result == 7

    def test_no_op_when_neither_fk_given(self):
        result = log_llm_audit(call_site="x", model=None, prompt=None,
                               response=None, latency_ms=None)
        assert result is None

    @patch("core.llm_audit.get_connection")
    def test_no_op_does_not_touch_db(self, mock_get_conn):
        log_llm_audit(call_site="x", model=None, prompt=None,
                      response=None, latency_ms=None)
        mock_get_conn.assert_not_called()

    @patch("core.llm_audit.get_connection")
    def test_truncates_oversized_prompt_and_response_head_and_tail(self, mock_get_conn):
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        long_prompt = "HEAD" + "x" * (PROMPT_MAX_CHARS + 500) + "TAIL"
        long_response = "RHEAD" + "y" * (RESPONSE_MAX_CHARS + 500) + "RTAIL"
        log_llm_audit(call_site="s", model=None, prompt=long_prompt,
                      response=long_response, latency_ms=1, run_id=1)
        params = conn.execute.call_args[0][1]
        # (call_site, run_id, routing_log_id, model, prompt, response, latency_ms, error, created_at)
        stored_prompt, stored_response = params[4], params[5]
        # head+tail truncation keeps PROMPT_MAX_CHARS of content (first half +
        # last half) plus the truncation marker — so the stored length is the
        # content budget plus a small marker overhead, not exactly the budget.
        assert len(stored_prompt) <= PROMPT_MAX_CHARS + 50
        assert len(stored_response) <= RESPONSE_MAX_CHARS + 50
        # BOTH the instruction preamble and the tail survive
        assert stored_prompt.startswith("HEAD")
        assert stored_prompt.endswith("TAIL")
        assert stored_response.startswith("RHEAD")
        assert stored_response.endswith("RTAIL")
        assert "truncated" in stored_prompt
        assert "truncated" in stored_response

    @patch("core.llm_audit.get_connection")
    def test_redacts_credentials_in_prompt_and_response(self, mock_get_conn):
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        log_llm_audit(
            call_site="s", model=None,
            prompt="GEMINI_API_KEY=AIzaSyDummyDummyDummyDummyDummyDummy1234",
            response='{"notes": "token = ghp_1234567890abcdefghijklmnopqrstuvwxyz"}',
            latency_ms=1, run_id=1,
        )
        params = conn.execute.call_args[0][1]
        stored_prompt, stored_response = params[4], params[5]
        assert "AIzaSyDummyDummyDummyDummyDummyDummy1234" not in stored_prompt
        assert "[REDACTED]" in stored_prompt
        assert "ghp_1234567890abcdefghijklmnopqrstuvwxyz" not in stored_response
        assert "[REDACTED]" in stored_response

    def test_redact_helpers(self):
        assert _redact("api_key=supersecret") == "[REDACTED]"
        assert _redact("password: hunter2") == "[REDACTED]"
        assert _redact("token = abc123") == "[REDACTED]"
        assert _redact("AIzaSyDummyDummyDummyDummyDummyDummy1234") == "[REDACTED]"
        assert _redact("ghp_1234567890abcdefghijklmnopqrstuvwxyz") == "[REDACTED]"
        assert _redact("no secrets here") == "no secrets here"
        assert _redact(None) is None
        # head+tail keeps both ends
        s = "A" * 10 + "B" * 10
        out = _truncate_head_tail(s, 10)
        assert out.startswith("A" * 5)
        assert out.endswith("B" * 5)
        assert "truncated" in out
        # small text unchanged
        assert _truncate_head_tail("short", 10) == "short"

    @patch("core.llm_audit.get_connection")
    def test_small_prompt_response_unchanged(self, mock_get_conn):
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        log_llm_audit(call_site="s", model="m", prompt="short prompt",
                      response="short response", latency_ms=1, run_id=1)
        params = conn.execute.call_args[0][1]
        assert params[4] == "short prompt"
        assert params[5] == "short response"

    @patch("core.llm_audit.get_connection", side_effect=RuntimeError("db down"))
    def test_never_raises_on_db_failure(self, mock_get_conn):
        result = log_llm_audit(call_site="s", model=None, prompt=None,
                               response=None, latency_ms=None, run_id=1)
        assert result is None
