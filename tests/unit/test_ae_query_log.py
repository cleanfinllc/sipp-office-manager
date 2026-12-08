"""
Unit tests for core/ae_query_log.py — the sole writer for ae_query_log.
"""
import json
from unittest.mock import MagicMock, patch

from core.ae_query_log import log_ae_query, TOOL_TRACE_MAX_CHARS, ANSWER_MAX_CHARS


def _mock_conn(returned_id=3):
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.execute.return_value.fetchone.return_value = {"id": returned_id}
    return conn


class TestLogAeQuery:
    @patch("core.ae_query_log.get_connection")
    def test_writes_row(self, mock_get_conn):
        mock_get_conn.return_value = _mock_conn()
        result = log_ae_query(
            question="what's the current output at Site1?", answer="123 kW",
            tool_trace=[{"tool": "get_site", "args": {}, "result_preview": "..."}],
            allowed_llcs=None, model="gemini-2.5-pro", source="cli",
            duration_ms=500, error=None,
        )
        assert result == 3

    @patch("core.ae_query_log.get_connection")
    def test_none_allowed_llcs_stores_null(self, mock_get_conn):
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        log_ae_query(question="q", answer="a", tool_trace=[], allowed_llcs=None,
                    model=None, source="cli", duration_ms=1)
        params = conn.execute.call_args[0][1]
        # (question, answer, tool_trace, allowed_llcs, model, source, duration_ms, error, created_at)
        assert params[3] is None

    @patch("core.ae_query_log.get_connection")
    def test_empty_set_allowed_llcs_is_not_treated_as_full_access(self, mock_get_conn):
        # A zero-portfolio RBAC scope is a real (very restrictive) scope, not
        # the same thing as None (unscoped/full access) — `if allowed_llcs`
        # would wrongly conflate the two since an empty set is falsy.
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        log_ae_query(question="q", answer="a", tool_trace=[], allowed_llcs=set(),
                    model=None, source="dashboard_chat", duration_ms=1)
        params = conn.execute.call_args[0][1]
        assert params[3] == "[]"

    @patch("core.ae_query_log.get_connection")
    def test_allowed_llcs_set_serialized_sorted(self, mock_get_conn):
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        log_ae_query(question="q", answer="a", tool_trace=[], allowed_llcs={"Entity3", "Entity1"},
                    model=None, source="cli", duration_ms=1)
        params = conn.execute.call_args[0][1]
        assert json.loads(params[3]) == ["Entity1", "Entity3"]

    @patch("core.ae_query_log.get_connection")
    def test_truncates_oversized_tool_trace(self, mock_get_conn):
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        huge_trace = [{"tool": "x", "args": {}, "result_preview": "y" * 100} for _ in range(500)]
        log_ae_query(question="q", answer="a", tool_trace=huge_trace, allowed_llcs=None,
                    model=None, source="cli", duration_ms=1)
        params = conn.execute.call_args[0][1]
        assert len(params[2]) == TOOL_TRACE_MAX_CHARS

    @patch("core.ae_query_log.get_connection")
    def test_truncates_oversized_answer(self, mock_get_conn):
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        log_ae_query(question="q", answer="a" * (ANSWER_MAX_CHARS + 100), tool_trace=[],
                    allowed_llcs=None, model=None, source="cli", duration_ms=1)
        params = conn.execute.call_args[0][1]
        assert len(params[1]) == ANSWER_MAX_CHARS

    @patch("core.ae_query_log.get_connection")
    def test_none_tool_trace_stores_empty_list(self, mock_get_conn):
        conn = _mock_conn()
        mock_get_conn.return_value = conn
        log_ae_query(question="q", answer=None, tool_trace=None, allowed_llcs=None,
                    model=None, source="cli", duration_ms=None, error="boom")
        params = conn.execute.call_args[0][1]
        assert params[2] == "[]"
        assert params[7] == "boom"

    @patch("core.ae_query_log.get_connection", side_effect=RuntimeError("db down"))
    def test_never_raises_on_db_failure(self, mock_get_conn):
        result = log_ae_query(question="q", answer=None, tool_trace=None, allowed_llcs=None,
                              model=None, source="cli", duration_ms=None, error="boom")
        assert result is None
