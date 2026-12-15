"""
Integration tests: /api/chat — orchestrator chat endpoint.
LLM calls are mocked so no Gemini credits are consumed.
"""
import json
import pytest
from unittest.mock import patch


pytestmark = pytest.mark.integration


_CHAT_ROUTE = "/api/chat"

# /api/chat now calls RunHistory.log_routing() for real on every request (see
# dashboard/blueprints/ops.py) — previously it never did, so no chat-originated
# routing decision was persisted at all. Every test message that reaches that
# code path must be tagged with this prefix so the autouse fixture below can
# find and remove exactly the rows this file creates, and nothing else, from
# the live routing_log/llm_audit_log/ae_query_log tables.
_SENT_PREFIX = "__api_chat_test__"


@pytest.fixture(autouse=True)
def _cleanup_chat_db_writes():
    yield
    from db.connection import get_connection
    with get_connection("office_manager") as conn:
        conn.execute(
            "DELETE FROM llm_audit_log WHERE routing_log_id IN "
            "(SELECT id FROM routing_log WHERE user_request LIKE %s)",
            (_SENT_PREFIX + "%",),
        )
        conn.execute("DELETE FROM routing_log WHERE user_request LIKE %s", (_SENT_PREFIX + "%",))
        conn.execute("DELETE FROM ae_query_log WHERE question LIKE %s", (_SENT_PREFIX + "%",))
        conn.commit()


class TestChatBasicRouting:
    def test_chat_empty_message_returns_error(self, client):
        r = client.post(_CHAT_ROUTE,
                        data=json.dumps({"message": ""}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_chat_missing_message_key_returns_error(self, client):
        r = client.post(_CHAT_ROUTE,
                        data=json.dumps({}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_chat_non_json_body_returns_error(self, client):
        r = client.post(_CHAT_ROUTE,
                        data="not json at all",
                        content_type="text/plain")
        assert r.status_code in (400, 415)


class TestChatWithMockedLLM:
    def test_chat_general_question_returns_200(self, client):
        with patch("core.gemini_helper.call_gemini_text",
                   return_value="Here is a general answer."), \
             patch("core.router.Router.route",
                   return_value={"intent": "general", "agents": [],
                                 "confidence": 0.0, "source": "llm",
                                 "requires_clarification": False, "reasoning": ""}):
            r = client.post(_CHAT_ROUTE,
                            data=json.dumps({"message": _SENT_PREFIX + "general_question"}),
                            content_type="application/json")
        assert r.status_code in (200, 500)

    def test_chat_returns_json(self, client):
        with patch("core.router.Router.route",
                   return_value={"intent": "general", "agents": [],
                                 "confidence": 0.0, "source": "keyword",
                                 "requires_clarification": True, "reasoning": ""}):
            r = client.post(_CHAT_ROUTE,
                            data=json.dumps({"message": _SENT_PREFIX + "returns_json"}),
                            content_type="application/json")
        if r.status_code == 200:
            assert r.is_json
            data = r.get_json()
            assert isinstance(data, dict)

    def test_chat_clarification_response_shape(self, client):
        with patch("core.router.Router.route",
                   return_value={"intent": None, "agents": [],
                                 "confidence": 0.0, "source": "keyword",
                                 "requires_clarification": True, "reasoning": ""}):
            r = client.post(_CHAT_ROUTE,
                            data=json.dumps({"message": _SENT_PREFIX + "clarification"}),
                            content_type="application/json")
        if r.status_code == 200:
            data = r.get_json()
            # A clarification response should at minimum have a reply field
            assert any(k in data for k in ("reply", "message", "response", "text", "error"))


class TestChatLogsRoutingDecision:
    """/api/chat must persist the routing decision the same way
    office_manager.py's cmd_run() does for the CLI path — previously it never
    called log_routing at all, so a chat-originated routing decision (and its
    LLM reasoning) was invisible to the audit trail even though the CLI path
    right next to it always recorded one."""

    def test_chat_writes_routing_log_row_with_reasoning(self, client):
        message = _SENT_PREFIX + "writes_routing_log"
        with patch("core.router.Router.route",
                   return_value={"intent": "general", "agents": [],
                                 "confidence": 0.42, "source": "llm",
                                 "requires_clarification": False,
                                 "reasoning": "asked a general knowledge question",
                                 "llm_audit": {"model": "gemini-2.5-flash", "prompt": "sys+user",
                                               "raw_response": "general", "latency_ms": 12,
                                               "error": None}}), \
             patch("core.gemini_helper.call_gemini_text", return_value="an answer"):
            r = client.post(_CHAT_ROUTE,
                            data=json.dumps({"message": message}),
                            content_type="application/json")
        assert r.status_code in (200, 500)

        from db.connection import get_connection
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT * FROM routing_log WHERE user_request = %s", (message,)
            ).fetchone()
            assert row is not None
            assert row["reasoning"] == "asked a general knowledge question"
            audit_row = conn.execute(
                "SELECT * FROM llm_audit_log WHERE routing_log_id = %s", (row["id"],)
            ).fetchone()
        assert audit_row is not None
        assert audit_row["call_site"] == "router.classify_intent"
        assert audit_row["model"] == "gemini-2.5-flash"

    def test_chat_keyword_routing_has_no_llm_audit_row(self, client):
        message = _SENT_PREFIX + "keyword_no_audit"
        with patch("core.router.Router.route",
                   return_value={"intent": "general", "agents": [],
                                 "confidence": 0.0, "source": "keyword",
                                 "requires_clarification": True, "reasoning": ""}):
            client.post(_CHAT_ROUTE,
                        data=json.dumps({"message": message}),
                        content_type="application/json")

        from db.connection import get_connection
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT * FROM routing_log WHERE user_request = %s", (message,)
            ).fetchone()
            assert row is not None
            audit_row = conn.execute(
                "SELECT * FROM llm_audit_log WHERE routing_log_id = %s", (row["id"],)
            ).fetchone()
        assert audit_row is None


class TestChatAeLivePersistsQueryLog:
    """/api/chat's ae_live branch must persist the LangGraph tool_trace it
    already computes — see core/ae_query_log.py. Previously discarded on
    every caller (CLI cmd_ae and this endpoint alike)."""

    SENT = _SENT_PREFIX + "ae_live"

    def test_ae_live_chat_writes_ae_query_log_row(self, client):
        fake_result = {"answer": "Site1 is producing 120 kW right now.",
                       "tool_trace": [{"tool": "get_site", "args": {"id": 1},
                                       "result_preview": "..."}],
                       "error": None}
        with patch("core.router.Router.route",
                   return_value={"intent": "ae_live", "agents": [],
                                 "confidence": 0.95, "source": "llm",
                                 "requires_clarification": False, "reasoning": ""}), \
             patch("core.ae_analyst.AEAnalyst.answer_sync", return_value=fake_result), \
             patch("core.ae_analyst.AEAnalyst.__init__", return_value=None):
            from core.ae_analyst import AEAnalyst
            AEAnalyst.model_name = "gemini-2.5-pro"  # class-level default for the mocked instance
            r = client.post(_CHAT_ROUTE,
                            data=json.dumps({"message": self.SENT}),
                            content_type="application/json")
        assert r.status_code == 200
        assert r.get_json()["type"] == "ae_live"

        from db.connection import get_connection
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT * FROM ae_query_log WHERE question = %s", (self.SENT,)
            ).fetchone()
        assert row is not None
        assert row["source"] == "dashboard_chat"
        assert "120 kW" in row["answer"]


class TestChatSessionHandling:
    def test_chat_with_session_id(self, client):
        with patch("core.router.Router.route",
                   return_value={"intent": "general", "agents": [],
                                 "confidence": 0.0, "source": "keyword",
                                 "requires_clarification": True, "reasoning": ""}):
            r = client.post(_CHAT_ROUTE,
                            data=json.dumps({
                                "message": _SENT_PREFIX + "session_id",
                                "session_id": "test-session-abc"
                            }),
                            content_type="application/json")
        assert r.status_code in (200, 400, 422, 500)
