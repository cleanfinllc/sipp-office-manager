"""
Integration tests: llm_audit_log gets a real row linked to routing_log/runs
when Router.classify_intent / Supervisor.review_output actually run against
the DB, mocked only at the LLM boundary. See core/llm_audit.py, migration
migrations/office_manager_db/versions/0009_llm_audit_ae_query_log.py.
"""
import pytest
from unittest.mock import MagicMock


pytestmark = pytest.mark.integration

SENT = "__llm_audit_log_smoke__"


@pytest.fixture()
def _cleanup(flask_app):
    yield
    from db.connection import get_connection
    with get_connection("office_manager") as conn:
        conn.execute(
            "DELETE FROM llm_audit_log WHERE routing_log_id IN "
            "(SELECT id FROM routing_log WHERE user_request = %s)",
            (SENT,),
        )
        conn.execute(
            "DELETE FROM llm_audit_log WHERE run_id IN "
            "(SELECT id FROM runs WHERE agent_key = %s)",
            (SENT,),
        )
        conn.execute("DELETE FROM routing_log WHERE user_request = %s", (SENT,))
        conn.execute("DELETE FROM runs WHERE agent_key = %s", (SENT,))
        conn.commit()


class TestRouterLLMAuditPersistence:
    def test_natural_language_run_writes_linked_llm_audit_row(self, flask_app, _cleanup):
        """A real Router.route() call against a mocked LLM must leave a
        routing_log row AND a linked llm_audit_log row with the real
        reasoning/prompt behind the decision — not the pre-fix empty string."""
        from core.llm_client import LLMClient
        from core.router import Router
        from core.run_history import RunHistory
        from core.llm_audit import log_llm_audit
        from db.connection import get_connection

        client = LLMClient.__new__(LLMClient)
        client._last_intent_audit = None
        client._last_review_audit = None
        client._backend = MagicMock()
        # Every task resolves to the mock: the fake has no config to build a
        # per-task backend from (LLMClient._backend_for, added with llm.json tasks).
        client._backend_for = lambda task: client._backend
        client._backend.model = "gemini-2.5-flash"
        client._backend.is_gemini = True
        client.is_available = lambda: True
        client._call_structured = MagicMock(return_value="run_ar_checker")
        client._explain_intent = MagicMock(return_value="user asked to run the AR check")
        client._orchestrator_model = lambda: None
        client.save_routing_example = MagicMock()

        router = Router(client, {"ar_checker": {"name": "AR Checker"}})
        routing = router.route(SENT)
        assert routing["reasoning"] == "user asked to run the AR check"

        history = RunHistory()
        routing_log_id = history.log_routing(
            user_request=SENT, model="gemini-2.5-flash",
            routed_to=routing["agents"], confidence=routing["confidence"],
            source=routing["source"], reasoning=routing["reasoning"],
        )
        assert routing_log_id is not None

        audit = routing["llm_audit"]
        row_id = log_llm_audit(
            call_site="router.classify_intent", routing_log_id=routing_log_id,
            model=audit["model"], prompt=audit["prompt"],
            response=audit["raw_response"], latency_ms=audit["latency_ms"],
            error=audit["error"],
        )
        assert row_id is not None

        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT * FROM llm_audit_log WHERE id = %s", (row_id,)
            ).fetchone()
            routing_row = conn.execute(
                "SELECT reasoning FROM routing_log WHERE id = %s", (routing_log_id,)
            ).fetchone()
        assert row["routing_log_id"] == routing_log_id
        assert row["run_id"] is None
        assert row["call_site"] == "router.classify_intent"
        # llm_audit_log.response is the raw DECISION output (just the intent
        # string — see core/llm_client.py's two-call design: the reasoning
        # call is separate and never touches the decision or its response).
        assert row["response"] == "run_ar_checker"
        # The reasoning text lands in routing_log.reasoning, not here.
        assert routing_row["reasoning"] == "user asked to run the AR check"


class TestSupervisorLLMAuditPersistence:
    def test_review_writes_linked_llm_audit_row(self, flask_app, _cleanup):
        from core.llm_client import LLMClient
        from core.supervisor import Supervisor
        from core.run_history import RunHistory
        from db.connection import get_connection

        history = RunHistory()
        run_id = history.start_run(agent_key=SENT, agent_name="Smoke Agent")

        client = LLMClient.__new__(LLMClient)
        client._last_intent_audit = None
        client._last_review_audit = None
        client._backend = MagicMock()
        # Every task resolves to the mock: the fake has no config to build a
        # per-task backend from (LLMClient._backend_for, added with llm.json tasks).
        client._backend_for = lambda task: client._backend
        client._backend.model = "gemini-2.5-flash"
        client.is_available = lambda: True
        client._call_json = MagicMock(return_value={"approved": True, "notes": "all good"})

        supervisor = Supervisor(client, history)
        supervisor.review(
            run_id=run_id, agent_key=SENT, agent_name="Smoke Agent",
            stdout="ok", stderr="", returncode=0, duration_seconds=1.0,
        )

        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT * FROM llm_audit_log WHERE run_id = %s AND call_site = %s",
                (run_id, "supervisor.review_output"),
            ).fetchone()
        assert row is not None
        assert "all good" in row["response"]
        assert row["error"] is None
