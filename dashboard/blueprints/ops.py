"""ops blueprint — routes extracted from dashboard/app.py."""
from flask import Blueprint
import json
import os
from core.audit_log import write_audit_event
from core.auth import ACCESS_PORTFOLIO, ACCESS_SELF, require_role
from core.infra_checks import overall_status as infra_overall_status
from db.connection import get_connection
from flask import Response, jsonify, request as flask_request, session as flask_session, stream_with_context
from flask_login import current_user
from dashboard.scope import _chat_scope_llcs, _redact_run, _scope_llcs_for_roles
from dashboard.state import (
    AGENT_RUN_CONFIGS,
    agent_dispatch_mode,
    CONFIG,
    ROOT,
    _RUNNABLE_AGENTS,
    _SEED_PROMPTS,
    _flags_to_cli_args,
    _stream_local,
    _trigger_cloud_run_job,
    history,
    logger,
    resolved_run_configs,
)
# api_chat() shadows the module-level `history` (RunHistory) with a local
# variable holding the conversation-turn list, so it needs its own name to
# reach RunHistory.log_routing — both names are bound to the same object.
from dashboard.state import history as _run_history

ops_bp = Blueprint("ops", __name__)


@ops_bp.record_once
def _start_reaper(_state):
    """A run stranded at 'running' (platform-killed container) is closed by a
    timer, not only at dashboard start-up."""
    from core.run_history import start_orphan_reaper
    start_orphan_reaper(_run_history)


@ops_bp.route("/api/runs")
@require_role("admin", "finance", "field_ops", "analyst")
def api_runs():
    limit = min(int(flask_request.args.get("limit", 50)), 500)
    return jsonify([_redact_run(r) for r in history.get_recent_runs(limit=limit)])

@ops_bp.route("/api/runs/<agent_key>")
@require_role("admin", "finance", "field_ops", "analyst")
def api_agent_runs(agent_key):
    return jsonify([_redact_run(r) for r in history.get_runs_for_agent(agent_key, limit=20)])

@ops_bp.route("/api/runs/delete/<int:run_id>", methods=["DELETE"])
@require_role("admin")
def api_run_delete(run_id):
    deleted = history.delete_run(run_id)
    if deleted:
        return jsonify({"ok": True})
    return jsonify({"error": "Run not found"}), 404

@ops_bp.route("/api/agents")
@require_role("admin", "finance", "field_ops", "analyst")
def api_agents():
    agents = CONFIG.get("agents", {})
    result = {}
    for key, cfg in agents.items():
        last = _redact_run(history.get_last_run(key))
        result[key] = {
            "name": cfg["name"],
            "description": cfg["description"],
            "schedule": cfg.get("schedule"),
            "last_run": last
        }
    return jsonify(result)

@ops_bp.route("/api/run-configs")
@require_role("admin", "finance", "field_ops", "analyst")
def api_run_configs():
    """Run-modal field definitions, from the ONE definition in state.py.

    The template used to hand-maintain a parallel JS copy; they drifted, and a
    project-company dropdown fix landed on the Sizing Calculator page while
    the Run modal kept a free-text box. Dropdown options that depend on the
    database and the caller's entitled portfolios are resolved here, per
    request, so the browser never decides what is selectable.
    """
    return jsonify(resolved_run_configs())

@ops_bp.route("/api/llm")
@ops_bp.route("/api/ollama")  # backwards compat for any cached bookmarks
@require_role("admin", "finance", "field_ops", "analyst")
def api_llm():
    """Returns Gemini API status + the ACTUAL resolved model config (A3)."""
    api_key_set = bool(os.environ.get("GEMINI_API_KEY"))
    # A3: report the resolved configuration, never a hardcoded string — the
    # dataclass is the single source for task→model mapping.
    try:
        from core.llm_client import LLMConfig
        cfg = LLMConfig.from_config()
        resolved = cfg.task_settings("sql")[0]
        orchestrator = cfg.task_settings("routing")[0]
        tasks = {t: dict(zip(("model", "thinking_level"), cfg.task_settings(t)))
                 for t in sorted({"default", *(cfg.tasks or {})})}
    except Exception:
        resolved = LLMConfig().gemini_model
        orchestrator = None
        tasks = {}
    return jsonify({
        "available": api_key_set,
        "provider": "gemini",
        "model": resolved,
        "orchestrator_model": orchestrator,
        "tasks": tasks,
    })

@ops_bp.route("/api/run/<int:run_id>")
@require_role("admin", "finance", "field_ops", "analyst")
def api_run_detail(run_id):
    run = history.get_run(run_id)
    if not run:
        return jsonify({"error": "not found"}), 404
    return jsonify(_redact_run(run))

@ops_bp.route("/api/runs/correlation/<int:run_id>")
@require_role("admin", "finance", "field_ops", "analyst")
def api_run_correlation(run_id):
    """Return correlation data (trace, quality) for a specific run (Gap 3)."""
    run = history.get_run(run_id)
    if not run:
        return jsonify({"error": "not found"}), 404
    return jsonify({
        "run_id": run_id,
        "entry_trace": run.get("entry_trace"),
        "correlation_quality": run.get("correlation_quality", "none"),
        "thread_id": run.get("thread_id"),
    })

@ops_bp.route("/api/chat", methods=["POST"])
@require_role("admin", "finance", "field_ops", "analyst", access=ACCESS_PORTFOLIO)
def api_chat():
    data = flask_request.json or {}
    message = (data.get("message") or "").strip()
    history = data.get("history") or []
    if not message:
        return jsonify({"error": "empty message"}), 400

    if not os.environ.get("GEMINI_API_KEY"):
        return jsonify({"type": "error",
                        "response": "GEMINI_API_KEY not set. Add it to your environment or Secret Manager."})

    try:
        from core.llm_client import LLMClient
        from core.router import Router

        client = LLMClient()
        router = Router(client, CONFIG["agents"])
        routing = router.route(message, history=history)

        # Log the routing decision the same way office_manager.py's cmd_run()
        # does for the CLI path — unconditionally, before branching on intent,
        # so a chat-originated decision is just as reconstructible as one made
        # via `python office_manager.py run`. Previously /api/chat never
        # called log_routing at all, so no chat routing decision — including
        # its LLM reasoning — was ever persisted.
        try:
            routing_log_id = _run_history.log_routing(
                user_request=message,
                model=CONFIG.get("llm", {}).get("model", "gemini-3.5-flash-lite"),
                routed_to=routing.get("agents", []),
                confidence=routing.get("confidence", 0),
                source=routing.get("source", ""),
                reasoning=routing.get("reasoning", ""),
            )
            if routing.get("llm_audit") and routing_log_id is not None:
                from core.llm_audit import log_llm_audit
                audit = routing["llm_audit"]
                log_llm_audit(
                    call_site="router.classify_intent", routing_log_id=routing_log_id,
                    model=audit.get("model"), prompt=audit.get("prompt"),
                    response=audit.get("raw_response"), latency_ms=audit.get("latency_ms"),
                    error=audit.get("error"),
                )
        except Exception:
            logger.exception("routing_log/llm_audit_log write failed in /api/chat")

        # Confirmation / acknowledgement → don't route to agents or DB
        if routing.get("intent") == "confirmation":
            return jsonify({
                "type": "answer",
                "response": "Got it! Let me know if you need anything else.",
            })

        # Lookups, recipes and gated actions → core/orchestrator. A failure there
        # falls through to the paths below rather than failing the chat.
        from core.router import ORCHESTRATOR_INTENTS
        if routing.get("intent") in ORCHESTRATOR_INTENTS:
            try:
                return jsonify(_orchestrator_turn(message, history, data, routing["intent"]))
            except Exception:
                logger.exception("orchestrator failed in /api/chat — falling back")

        # Agent action → show routing card
        if routing.get("agents") and routing.get("confidence", 0) >= 0.5:
            agent_names = [CONFIG["agents"][k]["name"]
                           for k in routing["agents"] if k in CONFIG["agents"]]
            parts = [f"I'd route this to: **{', '.join(agent_names)}**",
                     f"Intent: {routing.get('intent', '')}"]
            if routing.get("reasoning"):
                parts.append(f"Reasoning: {routing['reasoning']}")
            parts.append(f"To execute: `python office_manager.py run \"{message}\"`")
            return jsonify({
                "type": "route",
                "response": "\n\n".join(parts),
                "agents": routing["agents"],
                "confidence": routing.get("confidence", 0),
                "source": routing.get("source", ""),
            })

        # Live AE question → Gemini + PowerTrack MCP via LangGraph ReAct agent
        if routing.get("intent") == "ae_live":
            import time
            from core.ae_query_log import log_ae_query
            allowed = _chat_scope_llcs()
            t0 = time.perf_counter()
            try:
                from core.ae_analyst import AEAnalyst
                analyst = AEAnalyst()
                result = analyst.answer_sync(message, history=history, max_steps=16,
                                             allowed_llcs=allowed)
                try:
                    log_ae_query(
                        question=message, answer=result.get("answer"),
                        tool_trace=result.get("tool_trace") or [], allowed_llcs=allowed,
                        model=analyst.model_name, source="dashboard_chat",
                        duration_ms=int((time.perf_counter() - t0) * 1000),
                        error=result.get("error"),
                    )
                except Exception:
                    logger.exception("ae_query_log write failed")
                return jsonify({"type": "ae_live", "response": result["answer"],
                                "tool_trace": result.get("tool_trace", []),
                                "error": result.get("error")})
            except Exception as e:
                logger.exception("AE live chat failed")
                try:
                    log_ae_query(
                        question=message, answer=None, tool_trace=[], allowed_llcs=allowed,
                        model=None, source="dashboard_chat",
                        duration_ms=int((time.perf_counter() - t0) * 1000), error=str(e),
                    )
                except Exception:
                    logger.exception("ae_query_log write failed")
                return jsonify({"type": "ae_live",
                                "response": f"AE live mode failed: {e}",
                                "tool_trace": [], "error": str(e)})

        # Data question → DuckDB analyst
        if routing.get("intent", "").startswith("analyze_") or routing.get("intent") == "data_question":
            try:
                from core.data_analyst import DataAnalyst
                analyst = DataAnalyst(client)
                result = analyst.answer(message, allowed_llcs=_chat_scope_llcs())
                return jsonify({"type": "analyze", "response": result["answer"],
                                "sql": result.get("sql"), "rows": len(result.get("rows", []))})
            except Exception:
                logger.exception("DataAnalyst failed in /api/chat — falling through to general ask")

        # General knowledge fallback
        from core.gemini_helper import call_gemini_text
        from core.prompts import render
        answer = call_gemini_text(
            system=render("assistant_general"),
            user=message,
        )
        return jsonify({"type": "answer", "response": answer})

    except Exception as exc:
        return jsonify({"type": "error", "response": f"LLM error: {exc}"}), 500

# ── Orchestrator (core/orchestrator) ─────────────────────────────────────────

_ROLE_NAMES = ("admin", "finance", "field_ops", "analyst")


def _caller_roles() -> set:
    """The roles the orchestrator's policy checks an action against. Mirrors
    require_role: auth disabled or an API-key session is admin."""
    if os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") == "0" or flask_session.get("api_key_auth"):
        return {"admin"}
    if not getattr(current_user, "is_authenticated", False):
        return set()
    return {r for r in _ROLE_NAMES if current_user.has_role(r)}


def _caller_actor() -> str:
    return (getattr(current_user, "email", None)
            or ("api_key" if flask_session.get("api_key_auth") else "dashboard"))


def _runnable_agent_flags() -> dict:
    return {k: {f["name"] for f in (AGENT_RUN_CONFIGS.get(k) or {}).get("flags", [])}
            for k in _RUNNABLE_AGENTS}


def _orchestrator_turn(message: str, history: list, data: dict, intent: str) -> dict:
    from core.orchestrator.service import TurnRequest, handle

    req = TurnRequest(message=message, session_id=str(data.get("session_id") or "")[:64],
                      intent=intent, actor=_caller_actor(), roles=_caller_roles(),
                      scope_llcs=_chat_scope_llcs(), action_scope=_scope_llcs_for_roles,
                      history=history,
                      runnable_agents=_runnable_agent_flags(), agents=CONFIG.get("agents", {}))
    out = handle(req)
    out.pop("data", None)
    return out


def _orchestrator_launchers():
    """How an approved orchestrator action starts work: the same Cloud Run /
    local dispatch as the Run dialog and the O&M Ask-agent button."""
    from core.orchestrator.executor import Launchers
    from dashboard.blueprints.om import launch_case_agent_run
    from dashboard.state import _start_local_agent

    def case_agent(incident_id, actor):
        payload, code = launch_case_agent_run(int(incident_id), actor)
        if code >= 400:
            raise RuntimeError(payload.get("error") or f"case agent launch failed ({code})")
        return payload

    def om_dispatch(incident_ids, actor):
        argv = ["--dispatch-incident", ",".join(str(int(i)) for i in incident_ids), "--no-email"]
        mode = agent_dispatch_mode()
        if mode == "cloud":
            return {"mode": mode, **(_trigger_cloud_run_job("om_manager", argv) or {})}
        if mode != "local":
            raise RuntimeError(f"on-demand agent runs are not yet wired for cloud={mode}")
        script = ROOT / AGENT_RUN_CONFIGS["om_manager"]["script"]
        run_id, _lines, _done = _start_local_agent("om_manager", script, argv)
        return {"mode": mode, "run_id": run_id}

    return Launchers(case_agent=case_agent, om_dispatch=om_dispatch)


@ops_bp.route("/api/chat/actions/<int:action_id>/decide", methods=["POST"])
@require_role("admin", "field_ops", access=ACCESS_PORTFOLIO)
def api_chat_action_decide(action_id):
    """Approve or reject an action the orchestrator proposed. The executor
    claims the row atomically and re-runs the policy before acting."""
    from core.orchestrator.service import decide

    body = flask_request.get_json(silent=True) or {}
    decision = body.get("decision")
    if decision not in ("approve", "reject"):
        return jsonify({"error": "decision must be 'approve' or 'reject'"}), 400
    actor = _caller_actor()
    result = decide(action_id=action_id, approve=decision == "approve", actor=actor,
                    roles=_caller_roles(), scope_llcs=_chat_scope_llcs(),
                    action_scope=_scope_llcs_for_roles,
                    runnable_agents=_runnable_agent_flags(),
                    launchers=_orchestrator_launchers())
    write_audit_event("orchestrator_action", actor=actor,
                      detail={"action_id": action_id, "decision": decision,
                              "status": result.get("status")},
                      ip_address=flask_request.remote_addr)
    code = 200 if result.get("ok") else (404 if result.get("status") == "missing" else 409)
    return jsonify(result), code


@ops_bp.route("/api/execute/<agent_key>", methods=["POST"])
@require_role("admin")
def api_execute(agent_key):
    if agent_key not in _RUNNABLE_AGENTS:
        return jsonify({"error": f"Unknown or non-runnable agent: {agent_key}"}), 400

    data = flask_request.get_json(silent=True) or {}
    flags_input = data.get("flags", {})

    # Overlap guard (Q6): the AP in-flight guard was consulted only by
    # /api/ap/*, so this button could start a second run over a fetch in
    # flight and duplicate Drive PDFs. {"force": true} overrides.
    if not data.get("force"):
        from core.proc import DEFAULT_AGENT_TIMEOUT
        try:
            busy = _run_history.running_run(agent_key, DEFAULT_AGENT_TIMEOUT)
        except Exception:
            # An unreadable history must not block a deliberate launch.
            logger.exception("overlap guard could not read run history")
            busy = None
        if busy:
            return jsonify({
                "error": f"{agent_key} already has a run in progress "
                         f"(run #{busy.get('id')}). Wait for it, or resend with force.",
                "run_id": busy.get("id"),
            }), 409

    # The portfolio target travels INSIDE flags, so require_role's portfolio-aware
    # branch never sees it. Re-check entitlement here so a portfolio-scoped user
    # cannot run an agent against a portfolio they are not entitled to.
    portfolio = flags_input.get("portfolio")
    if (portfolio and portfolio != "all"
            and os.environ.get("DASHBOARD_REQUIRE_AUTH", "1") != "0"
            and not flask_session.get("api_key_auth")
            and getattr(current_user, "is_authenticated", False)
            and not current_user.is_platform_admin):
        ent = current_user.entitled_portfolios()
        if ent is not None and portfolio not in ent:
            return jsonify({"error": "Forbidden — portfolio not permitted"}), 403

    try:
        cli_args = _flags_to_cli_args(agent_key, flags_input)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        # A malformed AGENT_RUN_CONFIGS entry (e.g. a dropdown option missing
        # "value") used to surface as Flask's HTML 500, which the run popup read
        # as an empty SSE stream and reported as "Completed ✓".
        logger.exception("Malformed run config for %s", agent_key)
        return jsonify({"error": f"Malformed run config for {agent_key} — see server log"}), 500

    actor = getattr(current_user, "email", None) or ("api_key" if flask_session.get("api_key_auth") else "unknown")
    write_audit_event("agent_run", actor=actor,
                      detail={"agent": agent_key, "mode": "cloud"},
                      ip_address=flask_request.remote_addr)
    mode = agent_dispatch_mode()
    if mode in ("azure", "aws"):
        # A button that says "not supported here" is strictly better than one
        # that reports a Google auth error (Azure has no gcloud ADC and this
        # path used to 500 via _trigger_cloud_run_job -> google.auth.default();
        # AWS has ECS RunTask wiring deferred — same honest 501 until it lands).
        return jsonify({"error": f"On-demand agent runs are not yet wired for cloud={mode}"}), 501
    if mode == "cloud":
        try:
            result = _trigger_cloud_run_job(agent_key, cli_args)
            return jsonify(result)
        except Exception as exc:
            return jsonify({"error": f"Cloud Run trigger failed: {exc}"}), 500

    script_path = ROOT / AGENT_RUN_CONFIGS[agent_key]["script"]
    if not script_path.exists():
        return jsonify({"error": f"Script not found: {AGENT_RUN_CONFIGS[agent_key]['script']}"}), 500

    return Response(
        stream_with_context(_stream_local(agent_key, script_path, cli_args)),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@ops_bp.route("/api/entity-calendar")
@require_role("admin", "finance", "analyst")
def api_entity_calendar():
    try:
        with get_connection("office_manager") as conn:
            # `event_date >= CURRENT_DATE` used to be the whole filter, which hid
            # exactly the rows that matter most: a statutory filing that is past
            # due and still open vanished from the screen the day after it was
            # due. Overdue-but-open rows are now included and flagged; completed
            # ones are excluded regardless of date.
            rows = conn.execute("""
                SELECT id, event_id, event_date::text, event_title, entity_name,
                       event_type, state, notes, reminded_at::text, scraped_at::text,
                       completed_at::text,
                       (event_date - CURRENT_DATE) AS days_until,
                       (event_date < CURRENT_DATE) AS overdue
                FROM entity_calendar_events
                WHERE completed_at IS NULL AND status = 'active'
                ORDER BY event_date
            """).fetchall()
        events = [dict(r) for r in rows]
        last_scraped = max((e["scraped_at"] for e in events), default=None)
        upcoming = sum(1 for e in events if e["days_until"] is not None and 0 <= e["days_until"] <= 14)
        overdue = sum(1 for e in events if e["overdue"])
        return jsonify({"events": events, "last_scraped": last_scraped,
                        "upcoming_count": upcoming, "overdue_count": overdue})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ops_bp.route("/api/infra-check")
@require_role("admin")
def api_infra_check():
    try:
        with get_connection("office_manager") as conn:
            rows = conn.execute("""
                SELECT DISTINCT ON (check_name)
                       check_name, display_name, category, status,
                       checked_at::text, response_ms, error_msg, details::text
                FROM infra_health_checks
                ORDER BY check_name, checked_at DESC
            """).fetchall()
        checks = [dict(r) for r in rows]
        # Shared with run-infra-check.py, which derives its exit code from the
        # same set. The copy that used to live here had drifted — it omitted
        # cloud_sql_finance, dashboard_local and all five schema_* checks, so a
        # run the agent graded RED painted this panel YELLOW.
        overall = infra_overall_status({c["check_name"]: c["status"] for c in checks})
        last_run = max((c["checked_at"] for c in checks), default=None)
        return jsonify({
            "overall":  overall,
            "checks":   checks,
            "last_run": last_run,
            "passing":  sum(1 for c in checks if c["status"] == "pass"),
            "warning":  sum(1 for c in checks if c["status"] == "warn"),
            "failing":  sum(1 for c in checks if c["status"] == "fail"),
        })
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

def _prompts_user_id():
    """Row key for dashboard_user_prompts, or None when there is no user row.

    user_id is an integer FK to dashboard_users(id), so API-key callers and
    DASHBOARD_REQUIRE_AUTH=0 sessions (which have no user record) get None —
    they read the seed prompts and their saves are no-ops rather than a 500.
    """
    uid = getattr(current_user, "id", None)
    try:
        return int(uid) if uid is not None else None
    except (TypeError, ValueError):
        return None

@ops_bp.route("/api/me/prompts")
@require_role("admin", "finance", "field_ops", "analyst", access=ACCESS_SELF)
def api_get_prompts():
    """Return the current user's quick-prompt list (seeded with defaults if none saved)."""
    uid = _prompts_user_id()
    if uid is None:
        return jsonify({"prompts": _SEED_PROMPTS})
    try:
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT prompts FROM dashboard_user_prompts WHERE user_id = %s",
                (uid,),
            ).fetchone()
        if row and row["prompts"]:
            prompts = row["prompts"] if isinstance(row["prompts"], list) else json.loads(row["prompts"])
            return jsonify({"prompts": prompts})
        return jsonify({"prompts": _SEED_PROMPTS})
    except Exception:
        logger.exception("api_get_prompts failed")
        return jsonify({"prompts": _SEED_PROMPTS})

@ops_bp.route("/api/me/prompts", methods=["PUT"])
@require_role("admin", "finance", "field_ops", "analyst", access=ACCESS_SELF)
def api_put_prompts():
    """Save the current user's quick-prompt list.

    Body: {"prompts": [{"label": "...", "prompt": "..."}, ...]}
    Validates: ≤5 prompts, label ≤60 chars, prompt ≤500 chars.
    """
    data = flask_request.get_json(silent=True) or {}
    prompts = data.get("prompts")
    if not isinstance(prompts, list):
        return jsonify({"error": "prompts must be a list"}), 400
    if len(prompts) > 5:
        return jsonify({"error": "maximum 5 prompts"}), 400
    for p in prompts:
        if not isinstance(p, dict):
            return jsonify({"error": "each prompt must be an object"}), 400
        label = p.get("label", "")
        prompt = p.get("prompt", "")
        if not label or not prompt:
            return jsonify({"error": "each prompt must have label and prompt"}), 400
        if len(label) > 60:
            return jsonify({"error": f"label too long (max 60): {label[:30]}…"}), 400
        if len(prompt) > 500:
            return jsonify({"error": f"prompt too long (max 500): {prompt[:30]}…"}), 400

    uid = _prompts_user_id()
    if uid is None:
        return jsonify({"ok": True})  # no user row to attach to — silently ignore

    try:
        with get_connection("office_manager") as conn:
            conn.execute(
                """INSERT INTO dashboard_user_prompts (user_id, prompts, updated_at)
                   VALUES (%s, %s, NOW())
                   ON CONFLICT (user_id) DO UPDATE
                     SET prompts = EXCLUDED.prompts,
                         updated_at = EXCLUDED.updated_at""",
                (uid, json.dumps(prompts)),
            )
        return jsonify({"ok": True})
    except Exception:
        logger.exception("api_put_prompts failed")
        return jsonify({"error": "Internal server error"}), 500

@ops_bp.route("/api/integrations/status", methods=["GET"])
@require_role("admin")
def api_integrations_status():
    """P3 — Status of all external integrations."""
    integrations = []
    # Check each integration's credential availability
    for name, env_vars in [
        ("CAISO OASIS", ["OASIS_USERNAME", "OASIS_PASSWORD"]),
        ("QBO", ["QBO_ACCESS_TOKEN", "QBO_REALM_ID"]),
        ("SolarEdge", ["SOLAREDGE_API_KEY"]),
        ("Enphase", ["ENPHASE_API_KEY"]),
    ]:
        configured = all(os.environ.get(v) for v in env_vars)
        integrations.append({
            "name": name,
            "configured": configured,
            "status": "ready" if configured else "not_configured",
        })
    return jsonify(integrations)
