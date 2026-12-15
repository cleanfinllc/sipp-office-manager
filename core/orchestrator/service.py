"""The orchestrator's front door: plan -> recipe or tool loop -> gate -> record.

    handle(TurnRequest)  -> the answer, its sources, and gated proposals
    decide(action_id)    -> approve (claim, re-check, execute) or reject

The flow is a fixed pipeline, not a free-form agent:

1. **plan** — one structured model call picks a recipe and its parameters
   (``orchestrator_plan``). The router's intent is a hint, not a decision.
2. **work** — a recipe runs fixed lookups and decides its proposals in code;
   ``freeform`` runs a bounded loop over the read-only tool registry
   (``orchestrator_tools``), where the model may also propose actions.
3. **gate** — every proposal goes through ``policy.evaluate``.
4. **record** — the turn and its proposals are written to office_manager_db;
   nothing executes until a person approves (``decide``).

Durable state is Postgres, as with the case agent: no checkpointer, no
in-process session. The conversation context a follow-up needs ("those two
tickets") comes from this session's previous turns.
"""
from __future__ import annotations

import json
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

import structlog

from core.portfolio import is_complement_scope

from . import recipes, registry, store
from .actions import ACTIONS, ProposedAction
from .policy import PolicyContext, evaluate, targets_in_scope

logger = structlog.get_logger(__name__)

ORCHESTRATOR_INTENTS = ("lookup_invoice", "site_performance", "ticket_status", "orchestrate")
RECIPES = ("invoice_status", "site_performance", "ticket_status", "run_agent",
           "freeform", "general")

_DEFAULTS = {"enabled": True, "default_mode": "propose", "modes": {}, "max_tool_steps": 5,
             "mail_days": 180, "mail_purposes": ["ap"], "stall_days": 14, "context_turns": 3}


def config() -> dict:
    from core.config_loader import get_config
    cfg = dict(_DEFAULTS)
    cfg.update(get_config("orchestrator") or {})
    return cfg


@dataclass
class TurnRequest:
    message: str
    session_id: str = ""
    intent: str = ""
    actor: str = "unknown"
    roles: set[str] = field(default_factory=set)
    scope_llcs: set | None = None
    # roles -> llc set | None: the caller's scope for an ACTION needing those
    # roles (policy.PolicyContext.action_scope). None = scope_llcs for all.
    action_scope: Any = None
    history: list = field(default_factory=list)
    runnable_agents: dict[str, set[str]] = field(default_factory=dict)
    agents: dict[str, dict] = field(default_factory=dict)


def _default_llm(*, system: str, user: str, task: str):
    from core.gemini_helper import call_gemini_json_with_usage
    result, usage = call_gemini_json_with_usage(system=system, user=user, task=task)
    return result, usage or {}


def _add_usage(total: dict, usage: dict) -> None:
    for key in ("prompt_tokens", "output_tokens", "thought_tokens"):
        total[key] = int(total.get(key) or 0) + int((usage or {}).get(key) or 0)


# ── context ────────────────────────────────────────────────────────────────

def _context_text(turns: list[dict], history: list) -> str:
    lines = []
    for t in turns:
        obs = t.get("observed") or {}
        lines.append(f"- earlier request: {t.get('message', '')[:200]!r} -> recipe "
                     f"{t.get('recipe')} params {json.dumps(t.get('params') or {}, default=str)}"
                     + (f"; tickets seen {obs.get('incidents')}" if obs.get("incidents") else "")
                     + (f"; inverters seen {obs.get('inverters')}" if obs.get("inverters") else ""))
    if not lines:
        for h in (history or [])[-4:]:
            if isinstance(h, dict) and h.get("content"):
                lines.append(f"- {h.get('role', 'user')}: {str(h['content'])[:300]}")
    return "\n".join(lines) or "(none)"


def _scope_names(scope_llcs: set | None) -> set | None:
    """LLC legal names plus their short names and invoice aliases (AP's
    ``billed_to_llc`` uses any of them)."""
    if scope_llcs is None:
        return None
    from core.config_loader import get_config
    from core.portfolio import LlcScope, entity_names

    names = set(scope_llcs)
    for e in (get_config("entities") or {}).get("entities", []):
        if e.get("legal_name") in scope_llcs:
            names |= {n for n in [e.get("short_name"), *(e.get("invoice_name_aliases") or [])] if n}
    # Carry "home portfolio in scope" and the left-out entities' names along,
    # so a bill naming no LLC stays visible and one naming theirs does not.
    excluded = getattr(scope_llcs, "excluded", frozenset())
    return LlcScope(names, unowned=getattr(scope_llcs, "unowned", False),
                    excluded=entity_names(excluded))


def _mail_provider(cfg: dict):
    try:
        from core.providers.mail.factory import get_mail_provider
        return get_mail_provider(purpose=(cfg.get("mail_purposes") or ["ap"])[0])
    except Exception as exc:  # noqa: BLE001 - the lookup reports "mailbox not searched"
        logger.warning("orchestrator: no mail provider: %s", exc)
        return None


def _case_agent_enabled() -> bool:
    from core.config_loader import get_config
    return bool((get_config("om-agent") or {}).get("enabled", True))


def build_policy_context(*, roles: set, scope_llcs, om_conn, observed: dict,
                         runnable_agents: dict, cfg: dict, pending=None,
                         action_scope=None) -> PolicyContext:
    return PolicyContext(
        roles=set(roles), om_conn=om_conn, scope_llcs=scope_llcs,
        action_scope=action_scope,
        observed_inverters={int(i) for i in observed.get("inverters") or []},
        observed_incidents={int(i) for i in observed.get("incidents") or []},
        runnable_agents=runnable_agents, case_agent_enabled=_case_agent_enabled(),
        pending=set(pending or ()), modes=dict(cfg.get("modes") or {}),
        default_mode=cfg.get("default_mode") or "propose")


# ── plan ───────────────────────────────────────────────────────────────────

def plan(req: TurnRequest, context: str, *, llm: Callable, usage: dict) -> dict:
    from core.prompts import render

    agents = "\n".join(f"- {k}: {v.get('name', k)}" for k, v in sorted(req.agents.items())
                       if k in req.runnable_agents) or "(none)"
    result, spent = llm(system=render("orchestrator_plan", agents=agents),
                        user=render("orchestrator_plan_user", context=context,
                                    intent=req.intent or "(none)", message=req.message),
                        task="orchestrator_plan")
    _add_usage(usage, spent)
    if not isinstance(result, dict) or result.get("recipe") not in RECIPES:
        return {"recipe": "freeform", "params": {}, "reason": "planner gave no usable plan"}
    params = result.get("params") if isinstance(result.get("params"), dict) else {}
    return {"recipe": result["recipe"], "params": params, "reason": str(result.get("reason") or "")}


# ── freeform tool loop ─────────────────────────────────────────────────────

def freeform(req: TurnRequest, context: str, tctx: registry.ToolContext, *, llm: Callable,
             usage: dict, max_steps: int) -> tuple[str, list[ProposedAction], list[dict]]:
    from core.prompts import render

    actions = json.dumps([{"action": s.name, "required": list(s.required),
                           "optional": list(s.optional), "what": s.description}
                          for s in ACTIONS.values()], indent=1)
    system = render("orchestrator_tools", tools=json.dumps(registry.schema(), indent=1),
                    actions=actions, max_steps=max_steps, today=date.today().isoformat())
    results: list[str] = []
    trace: list[dict] = []
    for step in range(max_steps + 1):
        result, spent = llm(system=system,
                            user=render("orchestrator_tools_user", context=context,
                                        message=req.message,
                                        results="\n".join(results) or "(none yet)"),
                            task="orchestrator_tools")
        _add_usage(usage, spent)
        if not isinstance(result, dict):
            break
        calls = result.get("tools")
        if isinstance(calls, list) and calls and step < max_steps:
            for call in calls[:4]:
                if not isinstance(call, dict):
                    continue
                name = str(call.get("name") or "")
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                out = registry.run_tool(tctx, name, args)
                trace.append({"tool": name, "args": args,
                              "error": out.get("error") if isinstance(out, dict) else None})
                results.append(f"TOOL {name} {json.dumps(args, default=str)} -> "
                               f"{registry.compact(out)}")
            continue
        answer = str(result.get("answer") or "").strip()
        proposals = []
        for a in result.get("actions") or []:
            if isinstance(a, dict) and a.get("action"):
                proposals.append(ProposedAction(
                    str(a["action"]), a.get("args") if isinstance(a.get("args"), dict) else {},
                    str(a.get("rationale") or "")[:500], str(a.get("label") or a["action"])[:120]))
        if answer:
            return answer, proposals, trace
        break
    return ("I could not complete that request within the tool budget"
            + (" — partial results were gathered." if results else ".")), [], trace


# ── handle ─────────────────────────────────────────────────────────────────

def _connections(stack: ExitStack, get_connection) -> dict:
    return {k: stack.enter_context(get_connection(k)) for k in ("om", "ap", "office_manager")}


def handle(req: TurnRequest, *, llm: Callable | None = None, conns: dict | None = None,
           mail_provider: Any = "default", persist: bool = True,
           cfg: dict | None = None) -> dict:
    """Answer one chat turn. Returns the payload the dashboard renders."""
    cfg = cfg or config()
    llm = llm or _default_llm
    req.session_id = req.session_id or uuid.uuid4().hex
    usage: dict = {}
    with ExitStack() as stack:
        if conns is None:
            from db.connection import get_connection
            conns = _connections(stack, get_connection)
        office = conns.get("office_manager")
        turns = store.recent_turns(office, req.session_id, cfg["context_turns"]) \
            if persist and office is not None else []
        context = _context_text(turns, req.history)
        if mail_provider == "default":
            # the mailbox is the home portfolio's channel
            mail_provider = (_mail_provider(cfg) if req.scope_llcs is None
                             or is_complement_scope(req.scope_llcs) else None)

        planned = plan(req, context, llm=llm, usage=usage)
        recipe, params = planned["recipe"], planned["params"]
        tctx = registry.ToolContext(om_conn=conns["om"], ap_conn=conns["ap"],
                                    mail_provider=mail_provider, scope_llcs=req.scope_llcs,
                                    scope_names=_scope_names(req.scope_llcs),
                                    mail_days=int(cfg["mail_days"]))
        trace: list[dict] = []
        sources: list = []
        if recipe == "invoice_status":
            r = recipes.invoice_status(params, ap_conn=conns["ap"], om_conn=conns["om"],
                                       mail_provider=mail_provider,
                                       scope_names=tctx.scope_names,
                                       mail_days=int(cfg["mail_days"]))
        elif recipe == "site_performance":
            r = recipes.site_performance(params, om_conn=conns["om"], scope_llcs=req.scope_llcs,
                                         stall_days=int(cfg["stall_days"]))
        elif recipe == "ticket_status":
            r = recipes.ticket_status(params, om_conn=conns["om"], scope_llcs=req.scope_llcs,
                                      stall_days=int(cfg["stall_days"]))
        elif recipe == "run_agent":
            r = recipes.run_agent(params, req.agents)
        elif recipe == "general":
            from core.gemini_helper import call_gemini_text
            from core.prompts import render
            text = call_gemini_text(system=render("assistant_general"), user=req.message)
            r = recipes.RecipeResult(text or "The assistant could not answer just now — "
                                             "please try again.")
        else:
            answer, proposals, trace = freeform(req, context, tctx, llm=llm, usage=usage,
                                                max_steps=int(cfg["max_tool_steps"]))
            r = recipes.RecipeResult(answer, [], proposals, set(tctx.observed_inverters),
                                     set(tctx.observed_incidents))
        sources = r.sources
        observed = {"inverters": sorted(r.observed_inverters),
                    "incidents": sorted(r.observed_incidents)}

        pending = store.pending_keys(office) if persist and office is not None else set()
        pctx = build_policy_context(roles=req.roles, scope_llcs=req.scope_llcs,
                                    om_conn=conns["om"], observed=observed,
                                    runnable_agents=req.runnable_agents, cfg=cfg,
                                    pending=pending, action_scope=req.action_scope)
        decisions = [evaluate(p, pctx) for p in r.proposals]

        turn_id = None
        actions_out = []
        if persist and office is not None:
            turn_id = store.record_turn(
                office, session_id=req.session_id, actor=req.actor, message=req.message,
                intent=req.intent, recipe=recipe, params=params, answer=r.answer,
                sources=sources, tool_trace=trace, observed=observed, usage=usage)
            for d in decisions:
                aid = store.record_action(office, turn_id=turn_id, session_id=req.session_id,
                                          decision=d, observed=observed, proposed_by=req.actor)
                actions_out.append({"action_id": aid, **_action_view(d)})
            office.commit()
        else:
            actions_out = [_action_view(d) for d in decisions]

    return {"type": "orchestrator", "response": r.answer, "recipe": recipe, "params": params,
            "plan_reason": planned.get("reason", ""), "sources": sources,
            "actions": actions_out, "tool_trace": trace, "session_id": req.session_id,
            "turn_id": turn_id, "usage": usage, "data": r.data if not persist else None}


def _action_view(d) -> dict:
    status = "blocked" if not d.allowed else ("proposed" if d.mode == "propose" else "shadow")
    return {"action": d.action, "args": d.args, "label": d.label or d.action,
            "rationale": d.rationale, "status": status, "mode": d.mode,
            "blocked_reason": d.blocked_reason}


# ── decide ─────────────────────────────────────────────────────────────────

def _stored_args(row: dict) -> dict:
    """An action row's arguments as a dict (JSONB comes back parsed or as text)."""
    args = row.get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return {}
    return args if isinstance(args, dict) else {}


def decide(*, action_id: int, approve: bool, actor: str, roles: set, scope_llcs,
           runnable_agents: dict, launchers, conns: dict | None = None,
           cfg: dict | None = None, action_scope=None) -> dict:
    from . import executor

    cfg = cfg or config()
    with ExitStack() as stack:
        if conns is None:
            from db.connection import get_connection
            conns = _connections(stack, get_connection)
        office = conns["office_manager"]
        row = store.get_action(office, action_id)
        if row is None:
            return {"ok": False, "status": "missing", "error": "no such action"}
        if not approve:
            # Declining is a decision ON the target too. A caller outside the
            # action's portfolio gets the same answer as for an unknown id.
            pctx = build_policy_context(
                roles=roles, scope_llcs=scope_llcs, om_conn=conns["om"], observed={},
                runnable_agents=runnable_agents, cfg=cfg, action_scope=action_scope)
            if not targets_in_scope(row["action"], _stored_args(row), pctx):
                return {"ok": False, "status": "missing", "error": "no such action"}
            ok = store.reject(office, action_id, actor)
            return {"ok": ok, "action_id": action_id,
                    "status": "rejected" if ok else row["status"],
                    **({} if ok else {"error": "this action is not waiting for a decision"})}

        def build(observed: dict) -> PolicyContext:
            return build_policy_context(roles=roles, scope_llcs=scope_llcs, om_conn=conns["om"],
                                        observed=observed, runnable_agents=runnable_agents,
                                        cfg=cfg, action_scope=action_scope)

        return executor.approve(office_conn=office, om_conn=conns["om"], action_id=action_id,
                                actor=actor, build_context=build, launchers=launchers)
