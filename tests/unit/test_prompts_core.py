"""The core LLM call sites send tracked prompts, not inline text.

Each call site below used to build its instructions as a Python string. They
now render ``config/prompts/<id>.md`` (see ``core/prompts.py``), so every
request carries a ``RenderedPrompt`` whose id and hash the Gemini path logs.
These tests stub the model call and pin, per call site, WHICH prompt is sent —
a regression to an inline string (or to a concatenation, which drops the id)
fails here by name. The byte-for-byte equality with the old inline text was
verified once at migration time against HEAD; what is pinned here is that the
call sites keep going through the tracked files.
"""
from __future__ import annotations

import types
from unittest import mock

import pytest

from core import prompts
from core.prompts import RenderedPrompt

# id -> realistic variables (values are data, never template text)
REALISTIC = {
    "router_classify_intent": {"examples": "  User: run the AR check\n  Intent: run_ar_checker",
                               "text_fallback": True},
    "router_classify_intent_user": {"history": "  user: what was revenue?\n  assistant: $1,200",
                                    "message": "list open incidents"},
    "router_explain_intent": {"intent": "analyze_om"},
    "router_enum_instruction": {"intent_list": "run_ar_checker, analyze_om"},
    "sql_question": {"question": 'what was "PPA" revenue in January?'},
    "sql_schema_context": {},
    "sql_system": {"schema_context": "ar.ppa_invoices — id, project_co",
                   "examples": "Example 1:\n  Q: revenue\n  SQL: SELECT 1\n"},
    "analyst_synthesize_question": {"question": "revenue?", "sql": "SELECT 1",
                                    "data": "a | b\n1 | 2"},
    "supervisor_review": {},
    "llm_extract_structured": {"schema_json": '{\n  "type": "object"\n}'},
    "llm_resolve_site_name": {},
    "llm_resolve_site_name_user": {"name": "North", "candidates": "- North Campus\n- South Yard"},
    "llm_draft_email_opening": {},
    "llm_match_open_incident": {},
    "llm_match_open_incident_user": {"site_name": "Site A", "incoming_name": "Inv 2",
                                     "candidates": '- incident_id=4: inverter "Inv 2", fault=?, status=?'},
    "llm_chat": {},
    "ae_system": {"allowed_llcs": "Alpha Solar LLC, Beta Solar LLC",
                  "site_mapping": '- "Alpha" → "Alpha Site"',
                  "incidents": "  - TKT-00042 Inv 2 Non-Working"},
    "exit_review": {"agent_key": "ar_checker", "returncode": "7", "codes": "{0: 'ok'}",
                    "stdout_tail": "(empty)", "stderr_tail": "Traceback {{ x }}"},
    "exit_review_user": {},
    "log_checker_analyze": {},
    "log_checker_analyze_user": {"agent_key": "om_manager", "returncode": "2",
                                 "output": "line\n--- STDERR ---\n{% raw %}"},
    "assistant_general": {},
}


@pytest.mark.parametrize("prompt_id", sorted(REALISTIC))
def test_prompt_renders_with_realistic_variables(prompt_id):
    out = prompts.render(prompt_id, **REALISTIC[prompt_id])
    assert isinstance(out, RenderedPrompt) and out.prompt_id == prompt_id
    assert out.strip()
    for value in REALISTIC[prompt_id].values():
        if isinstance(value, str) and value:
            assert value in out, "a variable value must arrive verbatim, never re-parsed"


def test_optional_blocks_add_nothing_when_empty():
    assert not prompts.render("router_classify_intent", examples="",
                              text_fallback=False).endswith("nothing else.")
    assert "Similar past queries" not in prompts.render(
        "sql_system", schema_context="S", examples="")
    plain = prompts.render("ae_system", allowed_llcs=None, site_mapping="M", incidents="")
    assert "RESTRICTED ACCOUNT" not in plain and "RECENT INCIDENTS" not in plain
    # An empty-but-present scope (a user entitled to nothing) is still restricted.
    assert prompts.render("ae_system", allowed_llcs="", site_mapping="M",
                          incidents="").startswith("RESTRICTED ACCOUNT")


# ── core/llm_client.py ────────────────────────────────────────────────────

def _client(structured_raises=False):
    from core.llm_client import LLMClient, LLMConfig
    c = LLMClient.__new__(LLMClient)
    c.config = LLMConfig()
    c._resolution_cache, c._inverter_match_cache = {}, {}
    c.calls = []

    def structured(system, user, model_override=None, task=None):
        c.calls.append(("structured", system, user))
        if structured_raises:
            raise RuntimeError("schema call failed")
        return "run_ar_checker"

    def text(system, user, model_override=None, task=None):
        c.calls.append(("text", system, user))
        return "analyze_om"

    def js(system, user, task=None):
        c.calls.append(("json", system, user))
        return {"approved": True, "confidence": "high", "matched_incident_id": 1}

    def explain_backend(model_override=None, task=None):
        def gen(system, user):
            c.calls.append(("explain", system, user))
            return "because"
        return types.SimpleNamespace(generate_text=gen)

    c._call_structured, c._call_text, c._call_json = structured, text, js
    c._backend_for = lambda task: types.SimpleNamespace(model="m")
    c._resolve_backend = explain_backend
    return c


def _ids(calls):
    return [(kind, getattr(s, "prompt_id", None), getattr(u, "prompt_id", None))
            for kind, s, u in calls]


def _assert_rendered(calls):
    for kind, system, _user in calls:
        assert isinstance(system, RenderedPrompt), f"{kind} system is an inline string"


@pytest.mark.parametrize("raises", [False, True], ids=["structured", "text_fallback"])
def test_classify_intent_sends_the_router_prompts(raises):
    c = _client(structured_raises=raises)
    examples = [{"metadata": {"request": "run the AR check", "intent": "run_ar_checker"}}]
    with mock.patch("core.rag_retriever.retrieve_routing_examples", return_value=examples):
        c.classify_intent("list all open incidents across every site",
                          history=[{"role": "user", "content": "hello there"}])
    _assert_rendered(c.calls)
    decision = [k for k in _ids(c.calls) if k[0] != "explain"]
    assert all(s == "router_classify_intent" and u == "router_classify_intent_user"
               for _, s, u in decision)
    assert ("explain", "router_explain_intent", None) in _ids(c.calls)
    if raises:
        fallback = c.calls[1][1]
        assert fallback.endswith("Return only the category name, nothing else.")
        assert "Examples of past confirmed routings" in fallback


@pytest.mark.parametrize("call, expected", [
    (lambda c: c.generate_sql("revenue?", prompts.render("sql_system", schema_context="S",
                                                        examples="")),
     ("text", "sql_system", "sql_question")),
    (lambda c: c.review_output("rc=0"), ("json", "supervisor_review", None)),
    (lambda c: c.extract_structured("t", {"type": "object"}),
     ("json", "llm_extract_structured", None)),
    (lambda c: c.resolve_site_name("Nort", ["North Campus", "South"]),
     ("text", "llm_resolve_site_name", "llm_resolve_site_name_user")),
    (lambda c: c.draft_email_opening({"site": "A"}), ("text", "llm_draft_email_opening", None)),
    (lambda c: c.match_open_incident("Inv 2", "Site A",
                                     [{"incident_id": 1, "ae_inverter_name": "Inv 2"}]),
     ("json", "llm_match_open_incident", "llm_match_open_incident_user")),
    (lambda c: c.chat("hello"), ("text", "llm_chat", None)),
], ids=["generate_sql", "review_output", "extract_structured", "resolve_site_name",
        "draft_email_opening", "match_open_incident", "chat"])
def test_llm_client_call_sites_send_tracked_prompts(call, expected):
    c = _client()
    call(c)
    assert _ids(c.calls) == [expected]
    _assert_rendered(c.calls)


def test_litellm_enum_instruction_is_tracked():
    out = prompts.render("router_enum_instruction", intent_list="a, b")
    assert out.startswith("\n\nYou MUST respond with a JSON object")
    assert '{"intent": "analyze_financials"}' in out


# ── core/data_analyst.py ──────────────────────────────────────────────────

class _FakeLLM:
    def __init__(self):
        self.calls = []

    def generate_sql(self, question, schema):
        self.calls.append(schema)
        return "SELECT 1"

    def chat(self, message):
        self.calls.append(message)
        return "answer"


def _analyst():
    from core.data_analyst import DataAnalyst
    a = DataAnalyst.__new__(DataAnalyst)
    a.llm = _FakeLLM()
    return a


def test_schema_constants_are_rendered_prompts():
    from core import data_analyst
    assert data_analyst.SCHEMA_CONTEXT.prompt_id == "sql_schema_context"
    assert data_analyst.SQL_SYSTEM_PROMPT.prompt_id == "sql_system"
    assert data_analyst.SCHEMA_CONTEXT in data_analyst.SQL_SYSTEM_PROMPT


@pytest.mark.parametrize("examples", [[], [
    {"content": "Q: revenue\nSQL: SELECT 1", "metadata": {"sql": "SELECT 1"}},
    {"content": "Q: bad", "metadata": {"sql": "DROP TABLE x"}},
]], ids=["no_rag", "rag"])
def test_generate_sql_sends_sql_system(examples):
    a = _analyst()
    with mock.patch("core.rag_retriever.retrieve_similar_queries", return_value=examples), \
            mock.patch("core.vector_store.scope_key_for_allowed_llcs", return_value="k"):
        a._generate_sql("revenue?")
    sent = a.llm.calls[0]
    assert isinstance(sent, RenderedPrompt) and sent.prompt_id == "sql_system"
    assert ("Similar past queries" in sent) == bool(examples)
    assert "DROP TABLE" not in sent, "a non-read-only example must never reach the prompt"


def test_synthesize_sends_the_tracked_question_framing():
    a = _analyst()
    a._synthesize("revenue?", ["a"], [(1,)], "SELECT a FROM t")
    sent = a.llm.calls[0]
    assert isinstance(sent, RenderedPrompt) and sent.prompt_id == "analyst_synthesize_question"


# ── core/ae_analyst.py ────────────────────────────────────────────────────

@pytest.mark.parametrize("kwargs", [{}, {"query": "inverter down"},
                                    {"allowed_llcs": {"Alpha Solar LLC"}}],
                         ids=["default", "query", "restricted"])
def test_ae_system_prompt_is_tracked(kwargs):
    from core import ae_analyst
    incidents = [{"content": "TKT-00042 Inv 2 Non-Working"}]
    with mock.patch("core.rag_retriever.retrieve_recent_incidents", return_value=incidents):
        out = ae_analyst._build_system_prompt(**kwargs)
    assert isinstance(out, RenderedPrompt) and out.prompt_id == "ae_system"
    restricted = "allowed_llcs" in kwargs
    # Incident documents are indexed with no owner, so a portfolio-scoped
    # session is given none of them rather than another portfolio's tickets.
    assert ("TKT-00042 Inv 2 Non-Working" in out) == (not restricted)
    assert out.startswith("RESTRICTED ACCOUNT") == restricted


# ── core/exit_contract.py / core/log_checker.py ──────────────────────────

def test_exit_review_sends_tracked_prompts():
    from core.exit_contract import review_colour
    from core.llm_client import LLMClient

    class Stub(LLMClient):
        def __init__(self):
            self.calls = []

        def _call_text(self, system, user, model_override=None, task=None):
            self.calls.append((system, user))
            return "red"

    stub = Stub()
    review_colour(97, stdout="out", stderr="", agent_key="ar_checker", llm_client=stub)
    assert stub.calls, "an unclassified exit code must reach the LLM overlay"
    system, user = stub.calls[0]
    assert (system.prompt_id, user.prompt_id) == ("exit_review", "exit_review_user")


def test_log_checker_sends_tracked_prompts():
    from core.log_checker import LogChecker
    captured = []

    def fake(system, user):
        captured.append((system, user))
        return "FALSE POSITIVE"

    with mock.patch("core.gemini_helper.call_gemini_text", side_effect=fake):
        LogChecker.__new__(LogChecker)._gemini_analyze("out", "err", "om_manager", 2)
    system, user = captured[0]
    assert (system.prompt_id, user.prompt_id) == ("log_checker_analyze",
                                                  "log_checker_analyze_user")


# ── the general-knowledge fallback (CLI ask + dashboard chat) ─────────────

def test_cli_ask_sends_assistant_general(capsys):
    import office_manager
    captured = []
    with mock.patch("core.gemini_helper.call_gemini_text",
                    side_effect=lambda system, user: captured.append(system) or "ok"):
        office_manager.cmd_ask(types.SimpleNamespace(question=["what", "is", "a", "PPA?"]), {})
    assert captured[0].prompt_id == "assistant_general"


def test_dashboard_chat_fallback_sends_assistant_general(monkeypatch):
    from dashboard import app as app_mod
    from dashboard.blueprints import ops

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    router = mock.MagicMock()
    router.return_value.route.return_value = {"intent": "general", "agents": [],
                                              "confidence": 0}
    captured = []
    with mock.patch("core.llm_client.LLMClient"), \
            mock.patch("core.router.Router", router), \
            mock.patch.object(ops, "_run_history"), \
            mock.patch("core.gemini_helper.call_gemini_text",
                       side_effect=lambda system, user: captured.append(system) or "ok"), \
            app_mod.app.test_request_context("/api/chat", method="POST",
                                             json={"message": "what is a PPA?"}):
        ops.api_chat.__wrapped__()
    assert captured and captured[0].prompt_id == "assistant_general"
