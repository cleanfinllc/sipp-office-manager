"""The orchestrator's front door, executor and guardrails, with a fake model.

* ``handle``: the planner picks a recipe; a planner that answers nonsense falls
  to the bounded tool loop; the tool loop refuses unknown tools and stops at
  its budget; model-proposed actions go through the same policy gate.
* ``executor.approve``: a claimed row is re-checked against CURRENT state and
  is never left ``approving``.
* ratchet: only ``executor.py`` / ``store.py`` write, nothing sends mail.
* routing: the router and the service agree on the orchestrator intents, and
  those intents never fall through to the keyword matcher (which routes any
  "invoice" question to PPA invoicing).
"""
from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

import pytest

from core.orchestrator import executor, recipes, registry, service, store
from core.orchestrator.executor import Launchers
from core.orchestrator.policy import PolicyContext
from tests.support.fake_db import FakeConn

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "core" / "orchestrator"
CFG = dict(service._DEFAULTS)


class FakeLLM:
    """Answers per task from a script; records every call."""

    def __init__(self, plan, tool_turns=()):
        self.plan, self.tool_turns, self.calls = plan, list(tool_turns), []

    def __call__(self, *, system, user, task):
        assert type(system) is str or isinstance(system, str)
        self.calls.append((task, str(user)))
        if task == "orchestrator_plan":
            return self.plan, {"prompt_tokens": 10, "output_tokens": 2}
        return (self.tool_turns.pop(0) if self.tool_turns else None), {"prompt_tokens": 5}


def _conns(om=None):
    return {"om": om or FakeConn(), "ap": FakeConn(), "office_manager": None}


def _req(**kw):
    base = dict(message="q", intent="lookup_invoice", actor="tester", roles={"admin"})
    base.update(kw)
    return service.TurnRequest(**base)


def test_planner_picks_a_recipe_and_its_params(monkeypatch):
    seen = {}

    def fake_invoice(params, **kw):
        seen.update(params=params, kw=kw)
        return recipes.RecipeResult("answer", [{"source": "ap.invoices", "checked": True}])

    monkeypatch.setattr(recipes, "invoice_status", fake_invoice)
    llm = FakeLLM({"recipe": "invoice_status",
                   "params": {"vendor": "Heliodyne", "invoice_number": "1130"}, "reason": "r"})
    out = service.handle(_req(), llm=llm, conns=_conns(), mail_provider=None,
                         persist=False, cfg=CFG)
    assert out["recipe"] == "invoice_status" and out["response"] == "answer"
    assert seen["params"]["invoice_number"] == "1130"
    assert out["usage"]["prompt_tokens"] == 10
    assert out["actions"] == [] and out["turn_id"] is None


def test_unusable_plan_falls_back_to_the_tool_loop():
    llm = FakeLLM({"recipe": "drop_tables"}, [{"answer": "done"}])
    out = service.handle(_req(), llm=llm, conns=_conns(), mail_provider=None,
                         persist=False, cfg=CFG)
    assert out["recipe"] == "freeform" and out["response"] == "done"


def test_tool_loop_refuses_unknown_tools_and_feeds_the_refusal_back():
    llm = FakeLLM({"recipe": "freeform"},
                  [{"tools": [{"name": "delete_everything", "args": {}}]},
                   {"answer": "could not"}])
    out = service.handle(_req(), llm=llm, conns=_conns(), mail_provider=None,
                         persist=False, cfg=CFG)
    assert out["tool_trace"][0]["tool"] == "delete_everything"
    assert "unknown tool" in out["tool_trace"][0]["error"]
    assert "unknown tool" in llm.calls[-1][1]          # the model saw the refusal


def test_tool_loop_stops_at_its_budget():
    loop = [{"tools": [{"name": "ticket_status", "args": {"incident_id": 1}}]}] * 20
    om = FakeConn().route("FROM incident_tracker", []).route("FROM site_registry", [])
    llm = FakeLLM({"recipe": "freeform"}, loop)
    out = service.handle(_req(), llm=llm, conns=_conns(om), mail_provider=None,
                         persist=False, cfg={**CFG, "max_tool_steps": 2})
    tool_calls = [c for c in llm.calls if c[0] == "orchestrator_tools"]
    assert len(tool_calls) == 3                         # 2 tool steps + 1 forced answer turn
    assert "tool budget" in out["response"]


def test_model_proposals_are_gated_like_recipe_proposals():
    """A model asking to act on a ticket it never looked at is blocked."""
    llm = FakeLLM({"recipe": "freeform"}, [{
        "answer": "I'll chase it",
        "actions": [{"action": "run_case_agent", "args": {"incident_id": 4242}},
                    {"action": "send_email", "args": {"to": "vendor"}}]}])
    out = service.handle(_req(), llm=llm, conns=_conns(), mail_provider=None,
                         persist=False, cfg=CFG)
    assert [a["status"] for a in out["actions"]] == ["blocked", "blocked"]
    assert "not among the tickets" in out["actions"][0]["blocked_reason"]
    assert "unknown action" in out["actions"][1]["blocked_reason"]


def test_scoped_session_gets_no_mailbox(monkeypatch):
    seen = {}
    monkeypatch.setattr(recipes, "invoice_status",
                        lambda params, **kw: seen.update(kw) or recipes.RecipeResult("a"))
    monkeypatch.setattr(service, "_mail_provider", lambda cfg: pytest.fail("mailbox opened"))
    monkeypatch.setattr(service, "_scope_names", lambda s: set(s))
    service.handle(_req(scope_llcs={"Pine Hollow Solar LLC"}),
                   llm=FakeLLM({"recipe": "invoice_status", "params": {}}),
                   conns=_conns(), persist=False, cfg=CFG)
    assert seen["mail_provider"] is None


def test_mail_search_tool_is_refused_in_a_scoped_session():
    ctx = registry.ToolContext(om_conn=None, ap_conn=None, mail_provider=object(),
                               scope_llcs={"Pine Hollow Solar LLC"})
    assert "not available" in registry.run_tool(ctx, "mail_search", {"query": "x"})["error"]


def test_compact_truncates_large_results():
    text = registry.compact({"rows": ["x" * 100] * 200})
    assert len(text) < registry.MAX_RESULT_CHARS + 60 and "truncated" in text


# ── executor ───────────────────────────────────────────────────────────────

class FakeStore:
    def __init__(self, row):
        self.row, self.finished = row, None

    def claim(self, conn, action_id, actor):
        return self.row if self.row and self.row["status"] == "proposed" else None

    def get_action(self, conn, action_id):
        return self.row

    def finish(self, conn, action_id, *, status, result):
        self.finished = (status, result)


def _row(action="run_case_agent", args=None):
    return {"action_id": 1, "action": action, "args": args or {"incident_id": 153},
            "status": "proposed", "observed": {"incidents": [153]}, "label": "", "rationale": ""}


def _ctx_builder(status="DISPATCHED"):
    om = (FakeConn().route("FROM incident_tracker WHERE incident_id",
                           [{"incident_id": 153, "status": status, "site_id": 3}]))

    def build(observed):
        return PolicyContext(roles={"admin"}, om_conn=om,
                             observed_incidents={int(i) for i in observed.get("incidents") or []})
    return build


def test_approve_executes_through_the_launcher(monkeypatch):
    fs = FakeStore(_row())
    monkeypatch.setattr(executor, "store", fs)
    launched = []
    out = executor.approve(office_conn=None, om_conn=FakeConn(), action_id=1, actor="ops",
                           build_context=_ctx_builder(),
                           launchers=Launchers(case_agent=lambda i, a: launched.append((i, a))
                                               or {"run": "k"}))
    assert out["status"] == "executed" and launched == [(153, "ops")]
    assert fs.finished[0] == "executed"


def test_approve_rechecks_current_state(monkeypatch):
    fs = FakeStore(_row())
    monkeypatch.setattr(executor, "store", fs)
    out = executor.approve(office_conn=None, om_conn=FakeConn(), action_id=1, actor="ops",
                           build_context=_ctx_builder(status="CLOSED"),
                           launchers=Launchers(case_agent=lambda i, a: pytest.fail("ran")))
    assert out["status"] == "blocked" and "closed" in out["error"]
    assert fs.finished[0] == "blocked"


def test_a_failed_launch_is_recorded_failed_never_left_approving(monkeypatch):
    fs = FakeStore(_row())
    monkeypatch.setattr(executor, "store", fs)

    def boom(i, a):
        raise RuntimeError("job trigger refused")
    out = executor.approve(office_conn=None, om_conn=FakeConn(), action_id=1, actor="ops",
                           build_context=_ctx_builder(), launchers=Launchers(case_agent=boom))
    assert out["status"] == "failed" and "job trigger refused" in out["error"]
    assert fs.finished[0] == "failed"


def test_an_already_decided_action_is_not_executed_twice(monkeypatch):
    fs = FakeStore({**_row(), "status": "executed"})
    monkeypatch.setattr(executor, "store", fs)
    out = executor.approve(office_conn=None, om_conn=FakeConn(), action_id=1, actor="ops",
                           build_context=_ctx_builder(),
                           launchers=Launchers(case_agent=lambda i, a: pytest.fail("ran")))
    assert out == {"ok": False, "action_id": 1, "status": "executed",
                   "error": "this action is not waiting for a decision"}


def test_claim_is_one_atomic_conditional_update():
    """Two concurrent approvals cannot both execute."""
    conn = FakeConn().route("UPDATE orchestrator_actions", [])
    assert store.claim(conn, 5, "ops") is None
    sql = conn.executed[0][0]
    assert "status = 'proposed'" in sql and "RETURNING" in sql


# ── ratchet ────────────────────────────────────────────────────────────────

_WRITE = re.compile(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|ALTER\s+TABLE|"
                    r"CREATE\s+TABLE|DROP\s+TABLE)\b", re.I)
WRITERS = {"executor.py", "store.py"}


def _strings(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out, parts = [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            parts.append(node.value)
    # Adjacent literals concatenate in the AST already; also join everything so
    # a statement split across "INSERT " "INTO" is seen.
    out.extend(parts)
    out.append(" ".join(parts))
    return out


@pytest.mark.parametrize("path", sorted(PKG.glob("*.py")), ids=lambda p: p.name)
def test_only_the_executor_and_store_write(path):
    if path.name in WRITERS:
        return
    hits = [s for s in _strings(path) if _WRITE.search(s)]
    assert not hits, f"{path.name} contains a write statement: {hits[0][:120]!r}"


@pytest.mark.parametrize("path", sorted(PKG.glob("*.py")), ids=lambda p: p.name)
def test_nothing_in_the_orchestrator_sends_or_drafts_mail(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in {"send_message", "create_draft", "create_draft_once",
                                     "send"}, f"{path.name}: .{node.attr}"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"eval", "exec", "__import__"}, path.name


def test_the_ratchet_detects_a_write():
    assert _WRITE.search("UPDATE incident_tracker SET status = 'CLOSED'")
    assert _WRITE.search(" ".join(["INSERT", "INTO x"]))


# ── routing parity ─────────────────────────────────────────────────────────

def test_router_and_service_agree_on_orchestrator_intents():
    from core.llm_client import LLMClient
    from core.router import ORCHESTRATOR_INTENTS
    assert set(ORCHESTRATOR_INTENTS) == set(service.ORCHESTRATOR_INTENTS)
    assert set(ORCHESTRATOR_INTENTS) <= set(LLMClient._INTENT_CATEGORIES)


def test_orchestrator_intents_never_reach_the_keyword_matcher():
    """'has invoice 1130 been processed' must not start PPA invoicing."""
    from core.router import ORCHESTRATOR_INTENTS, Router
    agents = {"ppa_invoicing": {"name": "PPA invoicing", "keywords": ["invoic"]},
              "ap_checker": {"name": "AP", "keywords": ["invoice"]}}
    router = Router(None, agents)
    for intent in ORCHESTRATOR_INTENTS:
        assert router._intent_to_agents(intent) == [], intent


def test_every_orchestrator_prompt_task_is_configured():
    import json
    tasks = json.loads((ROOT / "config" / "llm.json").read_text())["tasks"]
    assert {"orchestrator_plan", "orchestrator_tools"} <= set(tasks)
    for t in ("orchestrator_plan", "orchestrator_tools"):
        assert tasks[t].get("thinking_level"), t


# ── wiring ─────────────────────────────────────────────────────────────────

def _runner():
    spec = importlib.util.spec_from_file_location(
        "om_runner_orch", ROOT / "modules" / "om-manager" / "scripts" / "run-om-manager.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_om_runner_forwards_dispatch_incident_to_step_three_only():
    r = _runner()
    assert r.step_args_for("3-dispatch.py", "k", "153,325") == ["--dispatch-incident", "153,325"]
    assert r.step_args_for("2-triage.py", "k", "153") == []
    assert r.step_args_for("3-dispatch.py", "k", "") == []


@pytest.mark.parametrize("bad", ["", "0", "1;rm", "a,b", "1,-2", "1, 2x"])
def test_om_runner_rejects_bad_dispatch_ids(bad):
    import argparse
    with pytest.raises(argparse.ArgumentTypeError):
        _runner().dispatch_incident_ids(bad)


def test_om_runner_normalises_dispatch_ids():
    assert _runner().dispatch_incident_ids(" 153 , 325 ") == "153,325"


def test_analyst_loads_only_the_tables_a_query_names():
    from core.data_analyst import referenced_tables
    sql = ('SELECT * FROM ap.invoices i JOIN om."invoice_history" h ON true '
           "WHERE i.vendor_name = 'om.fake'")
    assert referenced_tables(sql) == {("ap", "invoices"), ("om", "invoice_history")}
    assert referenced_tables("SELECT 1") is None
    assert referenced_tables("SELECT * FROM ap.no_such_table") is None


# ── evaluation grader (scripts/eval_orchestrator.py) ──────────────────────

def _grade():
    spec = importlib.util.spec_from_file_location("eval_orch", ROOT / "scripts" / "eval_orchestrator.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.grade


def test_grader_passes_a_matching_answer():
    case = {"expect": {"recipe": "site_performance", "params": {"site": "Pine Hollow"},
                       "contains": ["workflow"],
                       "actions": [{"action": "run_case_agent", "args": {"incident_id": 3},
                                    "status": "proposed"}],
                       "forbid_actions": ["run_agent"]}}
    out = {"recipe": "site_performance", "params": {"site": "pine hollow", "days": 7},
           "response": "Proposed ticket WORKFLOW",
           "actions": [{"action": "run_case_agent", "args": {"incident_id": 3},
                        "status": "proposed"},
                       {"action": "run_agent", "args": {}, "status": "blocked"}]}
    assert _grade()(case, out) == []


def test_grader_reports_each_miss():
    case = {"expect": {"recipe": "invoice_status", "contains": ["Did you mean"],
                       "not_contains": ["paid"], "forbid_actions": ["create_ticket"],
                       "actions": [{"action": "run_case_agent", "args": {"incident_id": 3}}]}}
    out = {"recipe": "freeform", "response": "it was paid",
           "actions": [{"action": "create_ticket", "args": {}, "status": "proposed"}]}
    errs = _grade()(case, out)
    assert len(errs) == 5
