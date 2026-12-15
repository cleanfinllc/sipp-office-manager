"""The case agent's graph — a small LangGraph StateGraph, not a free-form loop.

Nodes:

* **investigate** (optional, bounded by ``max_tool_steps``) — asks the model
  whether it needs one of the narrow read-only tools, runs them, appends the
  results.
* **decide** — one structured call returning the action list.
* **gate** — deterministic policy for every proposal.
* **record** — the executor records / queues / executes.

No checkpointer: a run is one short pass and the durable state is Postgres
(``agent_runs`` / ``agent_proposals``). Human approval is a proposal row a
person decides on, not a LangGraph ``interrupt()``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

import structlog

from . import executor as _executor
from .actions import parse_proposals
from .policy import evaluate
from .prompt import SYSTEM_PROMPT, prompt_hash
from .tools import TOOL_SCHEMA, run_tool

logger = structlog.get_logger(__name__)

_DEFAULT_CONFIG = {
    "enabled": True,
    "default_mode": "shadow",
    "modes": {},
    "max_cases_per_run": 40,
    "max_tool_steps": 6,
    "case_budget_tokens": 24000,
    "followup_default_days": 3,
}


@dataclass
class CaseRunResult:
    incident_id: int
    run_id: int | None = None
    status: str = "ok"          # ok | degraded | failed | skipped
    reason: str = ""
    # False when nothing looked at the case (the agent is disabled): the caller
    # must not treat the trigger as consumed (a follow-up timer keeps its date).
    handled: bool = True
    proposals: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"incident_id": self.incident_id, "run_id": self.run_id,
                "status": self.status, "reason": self.reason,
                "proposals": self.proposals, "usage": self.usage}


def config() -> dict:
    """om-agent.json through the config loader, with defaults underneath."""
    from core.config_loader import get_config
    raw = get_config("om-agent") or {}
    cfg = dict(_DEFAULT_CONFIG)
    cfg.update({k: v for k, v in raw.items() if k != "modes"})
    cfg["modes"] = dict(raw.get("modes") or {})
    return cfg


def _system(system_prompt: str) -> str:
    """The decide-turn system prompt actually sent (config/prompts/
    om_case_agent_decide.md): the base prompt plus the read-only tool list."""
    from core.prompts import render
    return render("om_case_agent_decide", base=str(system_prompt),
                  tool_schema=json.dumps(TOOL_SCHEMA, sort_keys=True))


def default_llm(*, system: str, user: str, task: str = "om_agent"):
    """Gemini JSON call that attaches its token usage as ``_usage``.

    ``agent_runs`` and the replay's tokens-per-case read it; without it both
    were always zero and the cost of the loop was invisible.
    """
    from core.gemini_helper import call_gemini_json_with_usage
    result, usage = call_gemini_json_with_usage(system=system, user=user, task=task)
    if isinstance(result, dict) and usage:
        result["_usage"] = usage
    return result


def _add_usage(total: dict, usage: dict) -> dict:
    for key in ("prompt_tokens", "output_tokens", "thought_tokens"):
        total[key] = int(total.get(key) or 0) + int(usage.get(key) or 0)
    for key in ("model", "task", "thinking_level"):
        if usage.get(key):
            total[key] = usage[key]
    return total


def decide_payload(system: str, user: str, *, llm: Callable[..., Any],
                   task: str = "om_agent") -> tuple[dict | None, dict]:
    """One structured decision call. Returns (payload, usage)."""
    try:
        result = llm(system=system, user=user, task=task)
    except TypeError:
        result = llm(system=system, user=user)
    if not isinstance(result, dict):
        return None, {}
    usage = result.pop("_usage", None) or {}
    return result, usage


def investigate(case, *, base_text: str, llm: Callable[..., Any],
                max_steps: int, usage: dict | None = None,
                system_prompt: str | None = None) -> tuple[str, list[str]]:
    """Optional, bounded tool use. Returns (extra prompt text, tool log).

    The model may ask for tools in ``{"tools": [{"name", "args"}]}``. Anything
    outside the allow-list is refused by :func:`run_tool` and recorded.
    """
    notes: list[str] = []
    log: list[str] = []
    steps = 0
    while steps < max(0, int(max_steps)):
        steps += 1
        from core.prompts import render
        ask = dict(system=render("om_case_agent_investigate",
                                 base=str(system_prompt if system_prompt is not None
                                          else SYSTEM_PROMPT)),
                   user=render("om_case_agent_investigate_user",
                               case_text=base_text, notes="\n".join(notes)))
        try:
            try:
                request = llm(**ask, task="om_agent")
            except TypeError:
                request = llm(**ask)
        except Exception:  # noqa: BLE001 - investigation is optional
            break
        if isinstance(request, dict):
            spent = request.pop("_usage", None)
            if spent and usage is not None:
                _add_usage(usage, spent)
        calls = request.get("tools") if isinstance(request, dict) else None
        if not isinstance(calls, list) or not calls:
            break
        for call in calls:
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "")
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            result = run_tool(case, name, args)
            notes.append(f"TOOL {name} -> {json.dumps(result, default=str)[:2000]}")
            log.append(name)
    return "\n".join(notes), log


# ── Graph nodes ─────────────────────────────────────────────────────────────

def _node_investigate(state: dict) -> dict:
    case = state["case"]
    spent: dict = {}
    tool_text, log = investigate(case, base_text=state["text"],
                                llm=state["llm"],
                                system_prompt=state.get("base_system"),
                                max_steps=int(state["config"].get("max_tool_steps") or 0),
                                usage=spent)
    # Tool output can carry vendor mail (a full message body): fenced like the
    # thread, with the markers neutralised.
    from core.om_case.case_file import UNTRUSTED_BEGIN, UNTRUSTED_END, neutralise
    fenced = (f"{UNTRUSTED_BEGIN}\n{neutralise(tool_text)}\n{UNTRUSTED_END}"
              if tool_text else "")
    user = state["text"] + ("\n\n[TOOL RESULTS]\n" + fenced if fenced else "")
    return {**state, "user": user, "tool_log": log, "investigate_usage": spent}


def _node_decide(state: dict) -> dict:
    payload, usage = decide_payload(state["system"], state["user"], llm=state["llm"])
    total = _add_usage(dict(state.get("investigate_usage") or {}), usage or {})
    return {**state, "payload": payload or {}, "usage": total}


def _node_gate(state: dict) -> dict:
    case = state["case"]
    proposed = parse_proposals(state.get("payload"))
    pairs = [(item, evaluate(item, case=case, config=state["config"],
                             existing_live=state["existing"]))
             for item in proposed]
    return {**state, "pairs": pairs}


def _node_record(state: dict) -> dict:
    """Record / queue / execute through the executor (the only writer)."""
    if state["dry_run"]:
        return {**state, "results": [
            {"action": decision.action, "args": decision.args,
             "mode": decision.mode, "allowed": decision.allowed,
             "blocked_reason": decision.blocked_reason,
             "rationale": item.rationale}
            for item, decision in state["pairs"]]}

    results: list[dict] = []
    existing = set(state["existing"])
    for item, decision in state["pairs"]:
        outcome = _executor.decide_and_execute(
            state["conn"], case=state["case"], decision=decision, proposed=item,
            run_id=state["run_id"], provider=state["provider"],
            config=state["config"])
        results.append({**outcome, "action": decision.action,
                        "mode": decision.mode, "rationale": item.rationale})
        if outcome.get("status") in ("pending", "shadow"):
            existing.add((decision.action, decision.args_hash))
    return {**state, "results": results, "existing": existing}


def build_graph():
    """Compile the four-node graph. Imported here so the rest of the module
    (and its tests) work without langgraph installed."""
    from langgraph.graph import END, StateGraph

    graph = StateGraph(dict)
    graph.add_node("investigate", _node_investigate)
    graph.add_node("decide", _node_decide)
    graph.add_node("gate", _node_gate)
    graph.add_node("record", _node_record)
    graph.set_entry_point("investigate")
    graph.add_edge("investigate", "decide")
    graph.add_edge("decide", "gate")
    graph.add_edge("gate", "record")
    graph.add_edge("record", END)
    return graph.compile()


# ── Entry points ────────────────────────────────────────────────────────────

def run_case(*, case, conn, provider=None, config: dict | None = None,
             trigger: str = "manual", trigger_key: str = "manual",
             llm: Callable[..., Any] | None = None, dry_run: bool = False,
             system_prompt: str = SYSTEM_PROMPT) -> CaseRunResult:
    """One ticket, one pass: load, investigate, decide, gate, record."""
    from core.om_case.case_file import render

    cfg = config or globals()["config"]()
    if not cfg.get("enabled", True):
        reason = "agent disabled in om-agent.json"
        if not dry_run:
            try:
                _executor.finish_queued(conn, incident_id=case.incident_id,
                                        trigger=trigger, trigger_key=trigger_key,
                                        reason=reason)
                conn.commit()
            except Exception:  # noqa: BLE001 - bookkeeping must not break a skip
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
        return CaseRunResult(case.incident_id, status="skipped", reason=reason,
                             handled=False)

    if llm is None:
        llm = default_llm

    text = render(case, budget_tokens=int(cfg.get("case_budget_tokens") or 24000))
    case_hash = case.case_hash()

    # Cost guard: pipeline/timer runs skip when nothing material changed in the
    # last 24 h. Mail and AP triggers never skip — the message IS the change.
    if not dry_run and trigger in ("pipeline", "timer"):
        prior = conn.execute(
            "SELECT run_id FROM agent_runs WHERE incident_id = ? AND case_hash = ? "
            "AND status = 'ok' AND trigger IN ('pipeline', 'timer') "
            "AND started_at >= NOW() - INTERVAL '24 hours' LIMIT 1",
            (case.incident_id, case_hash)).fetchone()
        if prior is not None:
            return CaseRunResult(
                case.incident_id, status="skipped",
                reason="case hash unchanged within 24h — not re-running")

    run_id = None
    if not dry_run:
        run_id = _executor.start_run(
            conn, incident_id=case.incident_id, trigger=trigger,
            trigger_key=trigger_key, case_hash=case_hash,
            model=str(cfg.get("model") or ""),
            # The hash of what the model is actually sent (base + tool list).
            prompt_hash=prompt_hash(_system(system_prompt)))
        if run_id is None:
            return CaseRunResult(
                case.incident_id, status="skipped",
                reason=f"trigger {trigger}/{trigger_key} already ran for this ticket")

    try:
        return _run_graph(case=case, conn=conn, provider=provider, cfg=cfg,
                          trigger=trigger, trigger_key=trigger_key, run_id=run_id,
                          llm=llm, dry_run=dry_run, system_prompt=system_prompt,
                          text=text)
    except Exception as exc:  # noqa: BLE001
        # A crash is recorded as a retryable run, never left 'running' and
        # never allowed to abort the caller's batch (one bad case used to stop
        # the whole mail poll before its cursor advanced, every 15 minutes).
        reason = f"{type(exc).__name__}: {exc}"
        logger.warning("case_run_crashed", incident_id=case.incident_id, error=reason)
        if run_id is not None:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            _executor.finish_run(conn, run_id, status="failed",
                                 error=(_executor.CRASH_PREFIX + reason)[:1000])
            conn.commit()
        return CaseRunResult(case.incident_id, run_id=run_id, status="failed",
                             reason=reason)


def _run_graph(*, case, conn, provider, cfg, trigger, trigger_key, run_id, llm,
               dry_run, system_prompt, text) -> CaseRunResult:
    state = {
        "case": case, "conn": conn, "provider": provider, "config": cfg,
        "trigger": trigger, "trigger_key": trigger_key, "run_id": run_id,
        "dry_run": dry_run, "llm": llm, "system": _system(system_prompt),
        "base_system": system_prompt,
        "text": text, "user": text, "payload": {}, "pairs": [],
        "results": [], "usage": {},
        "existing": (set() if dry_run
                     else _executor.open_proposal_keys(conn, case.incident_id,
                                                       run_id=run_id)),
    }
    final = build_graph().invoke(state)
    results = final.get("results") or []
    usage = final.get("usage") or {}

    if not final.get("payload"):
        if run_id is not None:
            _executor.finish_run(conn, run_id, status="degraded",
                                 error=_executor.LLM_UNAVAILABLE, usage=usage)
            conn.commit()
        return CaseRunResult(case.incident_id, run_id=run_id, status="degraded",
                             reason="LLM unavailable or returned no JSON")

    status = "degraded" if any(r.get("status") == "failed" for r in results) else "ok"
    if run_id is not None:
        _executor.finish_run(conn, run_id, status=status, usage=usage)
        conn.commit()

    return CaseRunResult(case.incident_id, run_id=run_id, status=status,
                         proposals=results, usage=usage)


def run_open_cases(*, conns, conn, provider=None, config: dict | None = None,
                   trigger: str = "pipeline", trigger_key: str = "",
                   llm: Callable[..., Any] | None = None, dry_run: bool = False,
                   limit: int | None = None, as_of: str | None = None
                   ) -> list[CaseRunResult]:
    """Every non-CLOSED ticket, capped by ``max_cases_per_run``.

    One case failing must not kill the batch: the failure is recorded on that
    case's result and the loop continues (``RunHealth`` counts it).
    """
    from core.om_case.case_file import build_case_file

    cfg = config or globals()["config"]()
    cap = int(limit or cfg.get("max_cases_per_run") or 40)
    rows = conn.execute(
        "SELECT incident_id FROM incident_tracker WHERE status <> 'CLOSED' "
        "ORDER BY detected_at LIMIT ?", (cap,)).fetchall()

    out: list[CaseRunResult] = []
    for row in rows:
        incident_id = row["incident_id"]
        try:
            case = build_case_file(incident_id, conns=conns, mail=provider,
                                   as_of=as_of)
            out.append(run_case(case=case, conn=conn, provider=provider,
                                config=cfg, trigger=trigger,
                                trigger_key=trigger_key or str(incident_id),
                                llm=llm, dry_run=dry_run))
        except Exception as exc:  # noqa: BLE001
            logger.warning("case_run_failed", incident_id=incident_id,
                           error=f"{type(exc).__name__}: {exc}")
            out.append(CaseRunResult(incident_id, status="failed",
                                     reason=f"{type(exc).__name__}: {exc}"))
    return out


