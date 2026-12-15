#!/usr/bin/env python3
"""
SIPP Office Manager
================================
AI orchestrator for solar asset management automation.

Usage:
  python office_manager.py run "<natural language request>"
  python office_manager.py run ar_checker --months 3
  python office_manager.py schedule          # show upcoming schedule
  python office_manager.py status            # show recent run history
  python office_manager.py monthly           # show monthly workflow
  python office_manager.py models            # show LLM configuration
  python office_manager.py ask "<question>"  # ask the LLM a question
  python office_manager.py dashboard         # start web dashboard

Examples:
  python office_manager.py run "run the AR check for last 3 months"
  python office_manager.py run "download bank statements"
  python office_manager.py run "run the monthly invoicing pipeline"
  python office_manager.py run file_renamer --path "C:/path/to/pdfs"
  python office_manager.py run om_manager --weekly-report
"""

from __future__ import annotations

import argparse
import json
import structlog
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

# A6: no sys.path shim — running `python office_manager.py` puts the repo root
# (the script's own directory) on sys.path[0], so `core.*`/`db.*` imports
# resolve without a manual insert.
ROOT = Path(__file__).parent

from core.logging_config import configure_logging
configure_logging()

from core.proc import DEFAULT_AGENT_TIMEOUT, make_sigterm_handler

# Process exit codes of `office_manager.py` itself (an agent's own code is
# returned as-is). 4 is the overlap guard (Q6); 2 is "asked to run something,
# nothing ran" and "monthly workflow stopped by a failed upstream step".
EXIT_NO_AGENT = 2
EXIT_UPSTREAM_BLOCKED = 2
EXIT_OVERLAP = 4

from core.config_loader import get_config
from types import SimpleNamespace

from core.config_loader import config_path as _config_path
# Same local-first rule as every other config read — the tracked copy is the
# CHANGE_ME template.
CONFIG_PATH = _config_path("office-config.json")
LOG_DIR = ROOT / "logs"

# Initialize business config loader
_company = get_config("company-profile")
BUSINESS_CONFIG = SimpleNamespace(**{k: v for k, v in _company.items() if isinstance(k, str)})

def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    # Override paths from config
    cfg["_log_dir"] = ROOT / cfg.get("log_dir", "logs")
    return cfg

def setup_logging(log_dir: Path):
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{datetime.now().strftime('%Y-%m-%d')}_office_manager.log"

def build_components(cfg: dict):
    """Instantiate all core components and agents."""
    from core.llm_client import LLMClient
    from core.router import Router
    from core.supervisor import Supervisor
    from core.run_history import RunHistory
    from agents import AGENT_CLASSES

    llm = LLMClient()

    history = RunHistory()
    supervisor = Supervisor(llm, history)

    # Instantiate agents from config
    agents = {}
    for key, agent_cfg in cfg["agents"].items():
        if key in AGENT_CLASSES:
            agents[key] = AGENT_CLASSES[key](agent_cfg)

    router = Router(llm, cfg["agents"])

    return llm, router, supervisor, history, agents

# ── Commands ───────────────────────────────────────────────────────────────────


def _confidence_gate_violation(routing: dict, yes: bool, dry_run: bool,
                               floor: float | None = None) -> str | None:
    """Return a refusal message when an LLM-sourced routing is too uncertain.

    C-2 (kimi-k3 C1): with the LLM router up, a low-confidence match can still
    dispatch a real pipeline on a hunch. For NATURAL-LANGUAGE (source "llm")
    routing only, refuse to auto-run when confidence < FLOOR (default 0.5,
    env SIPP_ROUTING_CONFIDENCE_FLOOR) unless --yes was passed. Direct agent
    keys (source "direct", confidence 1.0), the keyword fallback (source
    "keyword"), empty agent lists, and --dry-run are never gated.
    """
    if dry_run or yes:
        return None
    if routing.get("source") != "llm":
        return None
    if not routing.get("agents"):
        return None
    floor = (floor if floor is not None
             else float(os.environ.get("SIPP_ROUTING_CONFIDENCE_FLOOR", "0.5")))
    if routing.get("confidence", 0) < floor:
        return (
            f"Routing confidence {routing.get('confidence', 0):.0%} is below the "
            f"{floor:.0%} floor. Re-run with --yes to force execution."
        )
    return None


def cmd_run(args, cfg):
    """Route and execute a request."""
    # `--dry-run` is the AGENT's preview mode and is PASSED THROUGH to the
    # agent's script. `--plan` is the orchestrator's "show me what would run"
    # and executes nothing.
    #
    # They used to be the same flag, and the collision made the dashboard's
    # "Dry run — Preview only, no DB writes" checkbox a no-op in the cloud.
    # Locally the dashboard runs the module script directly, so the box gave a
    # real preview; in the cloud the run goes through `office_manager.py run
    # <agent> --dry-run`, which stripped the flag here, set args.dry_run, and
    # made BaseAgent print the command and return rc=0 WITHOUT running the
    # agent. Same checkbox, opposite meanings, and the cloud half reported
    # success having done nothing — for all 19 cloud agents, ar_checker and
    # ap_checker among them.
    #
    # argparse REMAINDER still swallows both when they follow the positional,
    # so rescue them by hand; --dry-run then goes BACK into extra so it reaches
    # build_args and, through it, the script.
    if args.extra and "--plan" in args.extra:
        args.extra = [x for x in args.extra if x != "--plan"]
        args.plan = True
    if args.extra and "--force" in args.extra:
        args.extra = [x for x in args.extra if x != "--force"]
        args.force = True
    args.agent_dry_run = bool(args.extra and "--dry-run" in args.extra) or \
        bool(getattr(args, "dry_run", False))
    if args.agent_dry_run and "--dry-run" not in (args.extra or []):
        args.extra = list(args.extra or []) + ["--dry-run"]

    _llm, router, supervisor, history, agents = build_components(cfg)

    # Determine if this is a direct agent key or natural language
    request = " ".join(args.request)
    direct_agent = request if request in agents else None

    if direct_agent:
        # Direct agent invocation
        routing = {
            "agents": [direct_agent],
            "intent": f"Direct invocation of {agents[direct_agent].name}",
            "parameters": {},  # filled per agent below (needs the agent's argparse)
            "confidence": 1.0,
            "source": "direct",
            "requires_clarification": False,
        }
    else:
        # Natural language routing via LLM
        print(f"\n🤖  Routing: \"{request}\"\n")
        routing = router.route(request)

        if routing.get("requires_clarification"):
            print(f"❓  {routing['clarification_question']}")
            return

        print(f"📍  Intent: {routing['intent']}")
        print(f"🎯  Routing to: {routing['agents']} (confidence={routing['confidence']:.0%})")
        print(f"🔍  Source: {routing['source'].upper()}")
        from core.router import PARAMETERS_IGNORED_NOTE
        print(f"ℹ️   {PARAMETERS_IGNORED_NOTE}")
        if routing.get("reasoning"):
            print(f"💭  Reasoning: {routing['reasoning']}")

        # Log routing decision
        routing_log_id = history.log_routing(
            user_request=request,
            model=cfg.get("llm", {}).get("model", "gemini-3.5-flash-lite"),
            routed_to=routing["agents"],
            confidence=routing["confidence"],
            source=routing["source"],
            reasoning=routing.get("reasoning", "")
        )

        # Persist the exact prompt/response behind the routing decision, if
        # the LLM path produced one (keyword fallback has no llm_audit).
        if routing.get("llm_audit") and routing_log_id is not None:
            try:
                from core.llm_audit import log_llm_audit
                audit = routing["llm_audit"]
                log_llm_audit(
                    call_site="router.classify_intent",
                    routing_log_id=routing_log_id,
                    model=audit.get("model"),
                    prompt=audit.get("prompt"),
                    response=audit.get("raw_response"),
                    latency_ms=audit.get("latency_ms"),
                    error=audit.get("error"),
                )
            except Exception as exc:
                structlog.get_logger(__name__).warning("llm_audit_log write failed", error=str(exc))

    if not routing["agents"]:
        if routing.get("intent", "").startswith("analyze_") or routing.get("intent") == "data_question":
            print("\n💡  This looks like a data question. Routing to the data analyst...")
            import types
            fake_args = types.SimpleNamespace(question=args.request)
            cmd_analyze(fake_args, cfg)
        elif routing.get("intent") == "ae_live":
            print("\n⚡  Live monitoring question. Routing to AlsoEnergy Live...")
            import types
            fake_args = types.SimpleNamespace(question=args.request)
            cmd_ae(fake_args, cfg)
        else:
            print("\n⚠️  No agent matched this request.")
            print("Try: rename, AR check, bank download, cash management, invoicing, O&M")
            print("For data questions use: python office_manager.py analyze \"<question>\"")
            print("For live monitoring use: python office_manager.py ae \"<question>\"")
            # Nothing ran, and the caller asked for something to run: that is
            # not success. (analyze/ae above answered the question.)
            return EXIT_NO_AGENT
        return

    # C-2: gate low-confidence LLM routing behind --yes (never for direct
    # keys, keyword fallback, or --dry-run). Placed BEFORE the execution guard
    # so a refused run never reaches a pipeline.
    # Either sense of "not for real" still bypasses the gate: --plan executes
    # nothing, and --dry-run reaches a script that returns before its writes.
    gate_msg = _confidence_gate_violation(
        routing, getattr(args, "yes", False),
        getattr(args, "plan", False) or getattr(args, "agent_dry_run", False))
    if gate_msg:
        print(f"\n🛑  {gate_msg}")
        sys.exit(2)

    # Execute each routed agent
    results = []
    blocked: list[str] = []
    # Test/CI guard: a misrouted request must fail loudly, never execute a
    # real pipeline (side effects: emails, dispatch drafts, DB writes).
    # Set by tests/test_orchestrator.py smoke tests — see 2026-06-12 incident
    # where 3 routing tests ran the O&M pipeline 9 times.
    if routing["agents"] and os.environ.get("SIPP_DENY_AGENT_EXEC") == "1":
        print(f"\n🛑  SIPP_DENY_AGENT_EXEC=1 — refusing to execute agents "
              f"{routing['agents']} (routing source: {routing.get('source')})")
        sys.exit(3)

    for agent_key in routing["agents"]:
        if agent_key not in agents:
            print(f"\n⚠️  Unknown agent key: {agent_key}")
            continue

        agent = agents[agent_key]
        params = dict(routing.get("parameters", {}))

        # Override with any extra CLI args
        if args.extra:
            params.update(_extra_params_to_dict(
                args.extra, boolean_flags=_script_boolean_flags(getattr(agent, "script_path", ""))))

        # Overlap guard (Q6): two runs of one agent over the same inputs are
        # how duplicate Drive PDFs and double dispatches happen. --force
        # overrides; --plan and --dry-run write nothing, so they are exempt.
        if not (getattr(args, "force", False) or getattr(args, "plan", False)
                or getattr(args, "agent_dry_run", False)):
            try:
                busy = history.running_run(agent_key, DEFAULT_AGENT_TIMEOUT)
            except Exception as exc:
                structlog.get_logger(__name__).warning(
                    "overlap_guard_unavailable", agent_key=agent_key, error=str(exc))
                busy = None
            if busy:
                print(f"\n🚫  {agent.name} already has a run in progress "
                      f"(run #{busy.get('id')}, started {busy.get('started_at')}). "
                      f"Refusing to start a second one — pass --force to override.")
                blocked.append(agent_key)
                continue

        # Record run start. `args` is the FULL argv the script will receive
        # (flags and values), `triggered_by` comes from SIPP_TRIGGER.
        run_id = history.start_run(
            agent_key=agent_key,
            agent_name=agent.name,
            args=_resolved_argv(agent, params),
            intent=routing.get("intent", request)
        )

        # Execute. SIGTERM (Cloud Run task timeout / shutdown) must record the
        # run instead of stranding it at 'running'.
        t_start = time.time()
        prev_handler = signal.signal(
            signal.SIGTERM, make_sigterm_handler(history, run_id, t_start))
        try:
            result = agent.run(params=params, plan=getattr(args, 'plan', False))
        finally:
            signal.signal(signal.SIGTERM, prev_handler)

        # Record finish
        history.finish_run(
            run_id=run_id,
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            duration_secs=result.duration_seconds
        )

        # Supervisor review
        print(f"\n🔎  Supervisor reviewing {agent.name}...")
        review = _review_or_fallback(supervisor, run_id, agent_key, agent, result)

        print(supervisor.format_review_for_console(review))
        results.append((agent_key, result, review))

    # Final summary if multiple agents ran
    if len(results) > 1:
        print(f"\n{'═'*60}")
        print(f"  📋  WORKFLOW SUMMARY ({len(results)} agents)")
        print(f"{'═'*60}")
        for key, res, rev in results:
            icon = "✅" if res.succeeded else "❌"
            print(f"  {icon}  {res.agent_name}: {rev.get('headline', '')}")
        print(f"{'═'*60}")

    # The process exit code is part of an agent's contract — infra_check's RED
    # is exit 2 — and scripts/cloud-entrypoint.sh execs this CLI as the Cloud
    # Run job command. Returning nothing here made EVERY job execution report
    # success regardless of outcome: `max_retries` never retried a real
    # failure, and any alert keyed on execution failure was blind. Found
    # 2026-08-16 by the autonomous production loop, when infra_check printed
    # "Exit code 2 — a CRITICAL check is down" and Cloud Run recorded
    # succeededCount=1. First non-zero wins, so a signal death (negative rc)
    # is not masked by a later success the way max() would mask it.
    for _key, res, _rev in results:
        if res.returncode != 0:
            return res.returncode
    if blocked:
        return EXIT_OVERLAP
    return 0

def cmd_status(args, cfg):
    """Show recent run history."""
    from core.run_history import RunHistory
    history = RunHistory()
    stats = history.get_stats()
    runs = history.get_recent_runs(limit=args.limit if hasattr(args, "limit") else 20)

    print(f"\n{'═'*65}")
    print(f"  📊  {BUSINESS_CONFIG.company_name.upper()} OFFICE MANAGER — STATUS")
    print(f"{'═'*65}")
    print(f"  Total runs: {stats['total_runs']}  |  "
          f"Success: {stats['successes']}  |  "
          f"Failures: {stats['failures']}  |  "
          f"Success rate: {stats['success_rate']}%")
    if stats.get("action_needed", 0) > 0:
        print(f"  ⚠️  Action required on {stats['action_needed']} run(s)")

    print(f"\n{'─'*65}")
    print(f"  {'Agent':<25} {'Started':<20} {'Status':<10} {'Headline'}")
    print(f"{'─'*65}")

    STATUS_ICONS = {
        "success": "✅", "failure": "❌", "warning": "⚠️",
        "partial": "🟡", "running": "🔄"
    }

    for run in runs:
        icon = STATUS_ICONS.get(run.get("status", ""), "?")
        started = run.get("started_at", "")[:16].replace("T", " ")
        headline = (run.get("headline") or run.get("status", ""))[:35]
        print(f"  {run['agent_name']:<25} {started:<20} {icon:<3} {headline}")

    print(f"{'─'*65}")
    print("\n  By agent:")
    for a in stats["agents"]:
        last = (a.get("last_run") or "never")[:16].replace("T", " ")
        rate = round(a["successes"] / a["total_runs"] * 100) if a["total_runs"] else 0
        print(f"    {a['agent_name']:<30} {a['total_runs']:>3} runs  "
              f"last: {last}  {rate}% OK")
    print()

def cmd_schedule(args, cfg):
    """Show the monthly schedule."""
    from core.router import Router
    router = Router(None, cfg["agents"])

    print(f"\n{'═'*55}")
    print(f"  📅  {BUSINESS_CONFIG.company_name.upper()} MONTHLY SCHEDULE")
    print(f"{'═'*55}")

    workflow = router.get_monthly_workflow()
    for step in workflow:
        agent_cfg = cfg["agents"].get(step["agent"], {})
        sched = agent_cfg.get("schedule", {})
        day = sched.get("day_of_month", "?")
        print(f"\n  Step {step['step']} — {step['when']} of month")
        print(f"    {agent_cfg.get('name', step['agent'])}")
        print(f"    {step['description']}")

    print("\n  Daily:")
    print("    O&M Manager (7 AM) — AlsoEnergy alerts + vendor dispatch")
    print("    O&M Threads (2 PM) — Monitor vendor quote threads")

    print("\n  Weekly:")
    for key, agent_cfg in cfg["agents"].items():
        sched = agent_cfg.get("schedule") or {}
        if sched.get("day_of_week"):
            day = sched["day_of_week"].capitalize()
            hour = sched.get("hour", 0)
            print(f"    {agent_cfg['name']} — {day}s at {hour:02d}:00 — {agent_cfg.get('description', '')[:60]}")

    print(f"\n{'═'*55}\n")

def cmd_monthly(args, cfg):
    """Run the full monthly workflow in sequence."""
    _llm, router, supervisor, history, agents = build_components(cfg)

    workflow = router.get_monthly_workflow()
    print(f"\n{'═'*60}")
    print(f"  🗓️  RUNNING MONTHLY WORKFLOW ({len(workflow)} steps)")
    print(f"{'═'*60}")

    prev_review = None
    first_rc = 0
    for step in workflow:
        agent_key = step["agent"]
        if agent_key not in agents:
            print(f"\n⚠️  Agent '{agent_key}' not found — skipping")
            continue

        # Check if previous step allows us to proceed
        if prev_review:
            can_proceed, reason = supervisor.can_proceed(prev_review, agent_key)
            if not can_proceed:
                print(f"\n🚫  STOPPING — {reason}")
                if first_rc == 0:
                    first_rc = EXIT_UPSTREAM_BLOCKED
                break

        agent = agents[agent_key]
        # `monthly --dry-run` defined the flag and never read it: every step
        # ran live. --dry-run is the AGENT's preview (passed through to the
        # script); --plan is the orchestrator's and runs nothing.
        params = {"--dry-run": True} if getattr(args, "dry_run", False) else {}
        run_id = history.start_run(agent_key, agent.name,
                                   args=_resolved_argv(agent, params),
                                   triggered_by="monthly_workflow",
                                   intent=step["description"])
        result = agent.run(params=params, plan=getattr(args, "plan", False))
        history.finish_run(run_id, result.returncode, result.stdout,
                           result.stderr, result.duration_seconds)

        prev_review = _review_or_fallback(supervisor, run_id, agent_key, agent, result)
        print(supervisor.format_review_for_console(prev_review))
        if result.returncode != 0 and first_rc == 0:
            first_rc = result.returncode
    # A failed step used to leave the process at exit 0.
    return first_rc

def cmd_models(args, cfg):
    """Show configured LLM provider and models."""
    from core.llm_client import LLMConfig
    llm_config = LLMConfig.from_config(str(_config_path("llm.json")))
    api_key_set = bool(os.environ.get("GEMINI_API_KEY") or llm_config.gemini_api_key)
    print(f"\n{'═'*50}")
    print("  LLM CONFIGURATION")
    print(f"{'═'*50}")
    print("  Provider:         Gemini API")
    print(f"  Model:            {llm_config.gemini_model}")
    print(f"  Timeout:          {llm_config.gemini_timeout}s")
    print(f"  API Key:          {'SET' if api_key_set else 'NOT SET (set GEMINI_API_KEY)'}")
    print(f"{'═'*50}\n")

def cmd_agents(args, cfg):
    """List all registered agents with description and schedule."""
    print(f"\n{'═'*65}")
    print(f"  🤖  {BUSINESS_CONFIG.company_name.upper()} OFFICE MANAGER — AGENTS ({len(cfg['agents'])})")
    print(f"{'═'*65}")
    for key, agent_cfg in cfg["agents"].items():
        sched = agent_cfg.get("schedule") or {}
        sched_str = sched.get("description", "On demand") if sched else "On demand"
        print(f"\n  {key}")
        print(f"    Name     : {agent_cfg['name']}")
        print(f"    Schedule : {sched_str}")
        print(f"    Path     : {agent_cfg.get('project_path', '?')}")
        print(f"    Desc     : {agent_cfg.get('description', '')[:90]}")
    print(f"\n{'═'*65}\n")

def cmd_ask(args, cfg):
    """Ask the LLM a free-form question."""
    from core.gemini_helper import call_gemini_text
    from core.prompts import render

    question = " ".join(args.question)
    print("\nAsking Gemini...")
    print(f"    {question}\n")
    try:
        answer = call_gemini_text(
            system=render("assistant_general"),
            user=question,
        )
        print(answer)
    except Exception as exc:
        print(f"\nLLM error: {exc}")
        print("Ensure GEMINI_API_KEY is set.")
    print("\nTip: for data questions (revenue, invoices, incidents) use:")
    print(f"    python office_manager.py analyze \"{question}\"")

def _cli_launchers():
    """Launchers for approved orchestrator actions from the CLI: the scripts run
    as local subprocesses, exactly as the scheduler would start them."""
    import subprocess

    from core.orchestrator.executor import Launchers

    om = ROOT / "modules" / "om-manager" / "scripts"

    def _start(script, argv):
        proc = subprocess.Popen([sys.executable, str(script), *argv], cwd=str(ROOT),
                                start_new_session=True)
        return {"mode": "local", "pid": proc.pid}

    return Launchers(
        case_agent=lambda iid, actor: _start(om / "8-case-agent.py",
                                             ["--incident", str(int(iid)), "--trigger", "manual",
                                              "--trigger-key", f"cli:{actor}:{iid}"]),
        om_dispatch=lambda ids, actor: _start(om / "run-om-manager.py",
                                              ["--dispatch-incident",
                                               ",".join(str(int(i)) for i in ids), "--no-email"]))


def cmd_chat(args, cfg):
    """Ask the orchestrator (lookups, recipes, gated actions); approve or reject
    an action it proposed with --approve / --reject ACTION_ID."""
    import getpass

    from core.orchestrator.service import TurnRequest, decide, handle

    actor = f"cli:{getpass.getuser()}"
    runnable = {k: set() for k in cfg.get("agents", {})}
    if args.approve or args.reject:
        result = decide(action_id=args.approve or args.reject, approve=bool(args.approve),
                        actor=actor, roles={"admin"}, scope_llcs=None,
                        runnable_agents=runnable, launchers=_cli_launchers())
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("ok") else 1
    if not args.message:
        print("Give a message, or --approve/--reject ACTION_ID.")
        return 2
    out = handle(TurnRequest(message=" ".join(args.message), session_id=args.session or "",
                             intent=args.intent or "orchestrate", actor=actor, roles={"admin"},
                             runnable_agents=runnable, agents=cfg.get("agents", {})),
                 persist=not args.no_record)
    print(f"\n[{out['recipe']}] {out.get('plan_reason', '')}\n")
    print(out["response"])
    for a in out["actions"]:
        ident = f"#{a['action_id']} " if a.get("action_id") else ""
        why = f" — {a['blocked_reason']}" if a.get("blocked_reason") else ""
        print(f"\n  {ident}[{a['status']}] {a['label']}{why}")
    if any(a.get("status") == "proposed" for a in out["actions"]):
        print("\nApprove with: python office_manager.py chat --approve <id>")
    print(f"\nsession: {out['session_id']}")
    return 0


def cmd_analyze(args, cfg):
    """Answer a data question by generating DuckDB SQL across all agent databases."""
    from core.llm_client import LLMClient
    from core.data_analyst import DataAnalyst

    llm = LLMClient()

    question = " ".join(args.question)
    analyst = DataAnalyst(llm)

    print(f"\n{'═'*65}")
    print("  🔍  DATA ANALYST  (DuckDB)")
    print(f"{'═'*65}")
    print(f"  Question: {question}\n")

    result = analyst.answer(question)

    sql   = result.get("sql")
    rows  = result.get("rows", [])
    cols  = result.get("columns", [])
    error = result.get("error")

    if sql:
        print(f"  SQL    : {sql}")
    if result.get("reasoning"):
        print(f"  Reason : {result['reasoning']}")

    if error:
        print(f"\n  ⚠️  Error: {error}")
    elif sql and rows:
        print(f"\n  Results: {len(rows)} row(s)")
        print(f"{'─'*65}")
        col_widths = [
            max(len(str(c)), max((len(str(r[i])) for r in rows), default=0))
            for i, c in enumerate(cols)
        ]
        header = "  " + "  |  ".join(str(c).ljust(col_widths[i]) for i, c in enumerate(cols))
        print(header)
        print("  " + "-" * (len(header) - 2))
        for row in rows[:50]:
            print("  " + "  |  ".join(
                str("" if v is None else v).ljust(col_widths[i])
                for i, v in enumerate(row)
            ))
        if len(rows) > 50:
            print(f"  ... ({len(rows)} total rows, first 50 shown)")
    elif sql:
        print("\n  Results: (no rows returned)")

    print(f"\n{'─'*65}")
    print("  💡  Answer:\n")
    for line in result["answer"].splitlines():
        print(f"  {line}")
    print(f"{'═'*65}\n")

def cmd_ae(args, cfg):
    """Answer a live AlsoEnergy question via Gemini + PowerTrack MCP."""
    import time
    from core.ae_analyst import AEAnalyst
    from core.ae_query_log import log_ae_query

    question = " ".join(args.question)

    print(f"\n{'═'*65}")
    print("  ⚡  ALSOENERGY LIVE  (PowerTrack MCP + Gemini)")
    print(f"{'═'*65}")
    print(f"  Question: {question}\n")

    analyst = AEAnalyst()
    t0 = time.perf_counter()
    result = analyst.answer_sync(question)
    duration_ms = int((time.perf_counter() - t0) * 1000)

    try:
        log_ae_query(
            question=question,
            answer=result.get("answer"),
            tool_trace=result.get("tool_trace") or [],
            allowed_llcs=None,
            model=analyst.model_name,
            source="cli",
            duration_ms=duration_ms,
            error=result.get("error"),
        )
    except Exception as exc:
        structlog.get_logger(__name__).warning("ae_query_log write failed", error=str(exc))

    trace = result.get("tool_trace") or []
    if trace:
        print(f"  Tool calls ({len(trace)}):")
        for i, tc in enumerate(trace, 1):
            args_preview = str(tc.get("args", ""))[:120]
            print(f"    {i}. {tc.get('tool', '?')}({args_preview})")
            if tc.get("result_preview"):
                print(f"       → {tc['result_preview']}")
        print()

    if result.get("error"):
        print(f"  ⚠️  Error: {result['error']}")

    print(f"{'─'*65}")
    print("  💡  Answer:\n")
    for line in str(result.get("answer", "")).splitlines():
        print(f"  {line}")
    print(f"{'═'*65}\n")

def cmd_warehouse(args, cfg):
    """Build (or show status of) the Cloud SQL data warehouse."""
    from core.warehouse_builder import WarehouseBuilder, WAREHOUSE_TABLES
    from db.connection import get_connection

    builder = WarehouseBuilder()

    if hasattr(args, "action") and args.action == "status":
        last = builder.last_built()
        print("\n  Warehouse: office_manager_db (Cloud SQL)")
        print(f"  Last built: {last or 'never'}")
        with get_connection("office_manager") as conn:
            for t in WAREHOUSE_TABLES:
                try:
                    n = conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()
                    print(f"    {t:<28} {n['n'] if n else 0:>5} rows")
                except Exception:
                    print(f"    {t:<28}  (missing)")
        print()
        return

    print(f"\n{'═'*65}")
    print(f"  🏗️  BUILDING {BUSINESS_CONFIG.company_name.upper()} DATA WAREHOUSE")
    print("  Target: office_manager_db (Cloud SQL)")
    print(f"{'═'*65}\n")

    report = builder.build()

    for table, count in report["tables"].items():
        print(f"  ✅  {table:<28} {count:>5} rows")

    for err in report.get("errors", []):
        print(f"  ❌  {err}")

    print(f"\n  Built in {report['duration_secs']:.1f}s")
    print("  Warehouse ready in: office_manager_db (Cloud SQL)")
    print("\n  Now try: python office_manager.py analyze \"show me the P&L by LLC for 2026\"")
    print(f"{'═'*65}\n")

def cmd_dashboard(args, cfg):
    """Start the web dashboard."""
    port = cfg.get("dashboard_port", 5050)
    dashboard_path = ROOT / "dashboard" / "app.py"
    if not dashboard_path.exists():
        print(f"❌  Dashboard not found at {dashboard_path}")
        return
    import subprocess
    print(f"\n🌐  Starting dashboard at http://localhost:{port}")
    subprocess.run([sys.executable, str(dashboard_path), "--port", str(port)])

# ── Helpers ────────────────────────────────────────────────────────────────────

def _script_boolean_flags(script_path) -> frozenset:
    """Flags the agent's script declares as on/off (``store_true`` /
    ``store_false``), derived from its ``add_argument`` calls — never hand-typed
    — so ``--rescan 2026-01`` does not swallow a positional as a value."""
    import ast
    flags: set[str] = set()
    try:
        tree = ast.parse(Path(script_path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return frozenset()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"):
            continue
        action = next((kw.value.value for kw in node.keywords
                       if kw.arg == "action" and isinstance(kw.value, ast.Constant)), None)
        if action in ("store_true", "store_false"):
            for a in node.args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str) \
                        and a.value.startswith("--"):
                    flags.add(a.value)
    return frozenset(flags)


def _extra_params_to_dict(extra: list, boolean_flags=frozenset()) -> dict:
    """Convert CLI extras to a params dict.

    ['--months', '3', '--rescan']  -> {'--months': '3', '--rescan': True}
    ['--months=6']                 -> {'--months': '6'}   (was a boolean key)
    ['--rescan', 'x'] with --rescan in *boolean_flags*
                                   -> {'--rescan': True, 'path': 'x'}
    A value that itself starts with '--' must use the ``=`` form
    (``--note=--weird``); a bare ``--a --b`` is two flags.
    """
    params = {}
    i = 0
    extra = extra or []
    while i < len(extra):
        tok = extra[i]
        if tok.startswith("--"):
            if "=" in tok:
                key, _, value = tok.partition("=")
                params[key] = value
                i += 1
            elif tok in boolean_flags:
                params[tok] = True
                i += 1
            elif i + 1 < len(extra) and not extra[i + 1].startswith("--"):
                params[tok] = extra[i + 1]
                i += 2
            else:
                params[tok] = True
                i += 1
        else:
            # positional — treat as "path"
            params["path"] = tok
            i += 1
    return params


def _resolved_argv(agent, params: dict) -> list:
    """The argv the agent's script will receive, for ``runs.args``."""
    try:
        return [str(a) for a in agent.resolved_args(params)]
    except Exception:
        return [str(k) for k in params]


def _review_or_fallback(supervisor, run_id, agent_key, agent, result) -> dict:
    """Supervisor review that can never take the process down with it."""
    try:
        return supervisor.review(
            run_id=run_id,
            agent_key=agent_key,
            agent_name=agent.name,
            stdout=result.stdout,
            stderr=result.stderr,
            returncode=result.returncode,
            duration_seconds=result.duration_seconds
        )
    except Exception as exc:
        structlog.get_logger(__name__).error("supervisor_crash",
                                               agent_key=agent_key, error=str(exc))
        review = {"status": "failure" if result.returncode != 0 else "success",
                  "headline": f"Review error: {exc}", "key_findings": [],
                  "action_required": False, "action_items": [], "risk_level": "low",
                  "full_summary": "", "approved": result.returncode == 0,
                  "reviewed_by": "error"}
        try:
            supervisor._save_review(run_id, review)
        except Exception:
            pass
        return review

# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    # Force UTF-8 output on Windows so box-drawing characters render correctly
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description=f"{BUSINESS_CONFIG.company_name} AI Office Manager",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    sub = parser.add_subparsers(dest="command")

    # run
    p_run = sub.add_parser("run", help="Route and execute an agent")
    p_run.add_argument("request", nargs="+",
                       help="Natural language request OR agent key (e.g. ar_checker)")
    p_run.add_argument("--plan", action="store_true",
                       help="Show what would run without executing the agent "
                            "(orchestrator-level; --dry-run is the AGENT's own "
                            "preview mode and DOES run it)")
    p_run.add_argument("--dry-run", action="store_true",
                       help="Preview without executing")
    p_run.add_argument("--force", action="store_true",
                       help="Start even if this agent already has a run in progress")
    p_run.add_argument("--yes", action="store_true",
                       help="Force execution of a low-confidence LLM routing (bypasses the confidence floor)")
    p_run.add_argument("extra", nargs=argparse.REMAINDER,
                       help="Extra flags passed to the agent")

    # status
    p_status = sub.add_parser("status", help="Show recent run history")
    p_status.add_argument("--limit", type=int, default=20)

    # schedule
    sub.add_parser("schedule", help="Show monthly schedule")

    # monthly
    p_monthly = sub.add_parser("monthly", help="Run full monthly workflow")
    p_monthly.add_argument("--plan", action="store_true",
                           help="Show what would run; execute nothing")
    p_monthly.add_argument("--dry-run", action="store_true",
                           help="Run every step in the AGENT's own preview mode")

    # models
    sub.add_parser("models", help="Show LLM configuration")

    # agents
    sub.add_parser("agents", help="List all registered agents")

    # ask
    p_ask = sub.add_parser("ask", help="Ask the LLM a question")
    p_ask.add_argument("question", nargs="+")

    # chat — the orchestrator (lookups, recipes, gated actions)
    p_chat = sub.add_parser("chat", help="Ask the orchestrator; approve/reject its proposed actions")
    p_chat.add_argument("message", nargs="*")
    p_chat.add_argument("--session", default="", help="continue a session (follow-ups)")
    p_chat.add_argument("--intent", default="", help="router intent hint (default: orchestrate)")
    p_chat.add_argument("--approve", type=int, metavar="ACTION_ID")
    p_chat.add_argument("--reject", type=int, metavar="ACTION_ID")
    p_chat.add_argument("--no-record", action="store_true",
                        help="answer without recording the turn or its proposals")

    # analyze
    p_analyze = sub.add_parser("analyze", help="Answer a data question using SQL on real agent databases")
    p_analyze.add_argument("question", nargs="+")

    # ae — live AlsoEnergy via PowerTrack MCP + Gemini ReAct agent
    p_ae = sub.add_parser("ae", help="Ask about LIVE AlsoEnergy data (current alerts, output, inverter status)")
    p_ae.add_argument("question", nargs="+")

    # warehouse
    p_wh = sub.add_parser("warehouse", help="Build or inspect the local data warehouse")
    p_wh.add_argument("action", nargs="?", default="build", choices=["build", "status"],
                      help="build (default) or status")

    # dashboard
    sub.add_parser("dashboard", help="Start web dashboard")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return

    cfg = load_config()
    setup_logging(cfg["_log_dir"])

    commands = {
        "run": cmd_run,
        "status": cmd_status,
        "schedule": cmd_schedule,
        "monthly": cmd_monthly,
        "models": cmd_models,
        "agents": cmd_agents,
        "ask": cmd_ask,
        "analyze": cmd_analyze,
        "chat": cmd_chat,
        "ae": cmd_ae,
        "warehouse": cmd_warehouse,
        "dashboard": cmd_dashboard,
    }

    # Propagate a command's exit code to the process. Only ints are honoured so
    # the commands that return a value for other reasons (or None) still exit 0.
    rc = commands[args.command](args, cfg)
    if isinstance(rc, int) and not isinstance(rc, bool) and rc != 0:
        sys.exit(rc)


if __name__ == "__main__":
    main()
