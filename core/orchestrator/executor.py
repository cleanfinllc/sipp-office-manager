"""The orchestrator's executor — the ONLY module here that acts.

It runs an action only after a person approved it, and only after the policy
re-evaluated it against current state (``approve``). Every action REUSES an
existing platform writer:

* ``create_ticket`` calls ``1-parse-alsoEnergy.create_incident`` — the same
  function the nightly CF lifecycle uses — with the same fault types and
  priorities (Non-Working -> HIGH_PRIORITY, Underperforming -> BATCH);
* dispatch and the case agent are handed to *launchers* the caller supplies
  (the dashboard's Cloud Run / local dispatch, or the CLI's subprocess), so
  this module never imports the dashboard and never touches mail itself;
* ``run_agent`` returns a hand-off for the Run dialog, whose ``/api/execute``
  keeps its own admin gate and flag validation.

No send path: nothing here calls a mail provider (pinned by
``tests/unit/test_orchestrator_write_ratchet.py``).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import structlog

from . import store
from .actions import ProposedAction
from .policy import PolicyContext, evaluate

logger = structlog.get_logger(__name__)

ROOT = Path(__file__).resolve().parents[2]
CF_PARSER = ROOT / "modules" / "om-manager" / "scripts" / "1-parse-alsoEnergy.py"


@dataclass
class Launchers:
    """How to start work that runs as its own job. Each returns a dict that
    describes what was started (shown to the person who approved)."""
    case_agent: Callable[[int, str], dict] | None = None
    om_dispatch: Callable[[list, str], dict] | None = None


def approve(*, office_conn, om_conn, action_id: int, actor: str,
            build_context: Callable[[dict], PolicyContext], launchers: Launchers) -> dict:
    """Claim, re-check, execute, record. Returns the action's final state."""
    row = store.claim(office_conn, action_id, actor)
    if row is None:
        current = store.get_action(office_conn, action_id)
        return {"ok": False, "action_id": action_id,
                "status": current["status"] if current else "missing",
                "error": "this action is not waiting for a decision"}

    proposed = ProposedAction(row["action"], dict(row["args"] or {}),
                              row.get("rationale") or "", row.get("label") or "")
    ctx = build_context(dict(row.get("observed") or {}))
    ctx.pending = set()   # this row is itself 'approving'; do not block on it
    decision = evaluate(proposed, ctx)
    if not decision.allowed:
        result = {"error": f"no longer allowed: {decision.blocked_reason}"}
        store.finish(office_conn, action_id, status="blocked", result=result)
        return {"ok": False, "action_id": action_id, "status": "blocked", **result}

    try:
        result = _execute(decision.action, decision.args, om_conn=om_conn,
                          actor=actor, launchers=launchers)
    except Exception as exc:  # noqa: BLE001 - a failed approval is recorded, never left 'approving'
        logger.exception("orchestrator action %s failed", action_id)
        try:
            om_conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        result = {"error": f"{type(exc).__name__}: {exc}"}
        store.finish(office_conn, action_id, status="failed", result=result)
        return {"ok": False, "action_id": action_id, "status": "failed", **result}
    store.finish(office_conn, action_id, status="executed", result=result)
    return {"ok": True, "action_id": action_id, "status": "executed", "result": result}


def _execute(action: str, args: dict[str, Any], *, om_conn, actor: str,
             launchers: Launchers) -> dict:
    if action == "create_ticket":
        return _create_ticket(om_conn, args, actor, launchers)
    if action == "dispatch_incidents":
        return _launch(launchers.om_dispatch, "dispatch", args["incident_ids"], actor)
    if action == "run_case_agent":
        return _launch(launchers.case_agent, "case agent", args["incident_id"], actor)
    if action == "run_agent":
        return {"handoff": "run_modal", "agent": args["agent"], "flags": args.get("flags") or {}}
    raise ValueError(f"no executor for {action!r}")


def _launch(fn, what: str, target, actor: str) -> dict:
    if fn is None:
        raise RuntimeError(f"no {what} launcher is available here")
    return fn(target, actor) or {}


def _create_ticket(om_conn, args: dict, actor: str, launchers: Launchers) -> dict:
    from core.script_loader import load_script

    inv = om_conn.execute(
        "SELECT inverter_id, ae_site_name, ae_inverter_name FROM inverter_registry "
        "WHERE inverter_id = ?", (args["inverter_id"],)).fetchone()
    latest = om_conn.execute(
        "SELECT report_date, cf_pct, status, site_avg_cf_pct FROM inverter_cf_daily "
        "WHERE inverter_id = ? ORDER BY report_date DESC LIMIT 1",
        (args["inverter_id"],)).fetchone()
    non_working = bool(latest) and (latest["status"] or "").lower() == "non-working"
    fault_type = "Non-Working" if non_working else "Underperforming"
    priority = "HIGH_PRIORITY" if non_working else "BATCH"
    cf = latest["cf_pct"] if latest else None
    details = "CF~0" if non_working else (f"CF={cf:.1f}%" if cf is not None else "CF unknown")
    detected = (f"{latest['report_date']}T00:00:00" if latest
                else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"))

    parser = load_script(CF_PARSER, "om_parse_alsoenergy_for_orchestrator")
    incident_id = parser.create_incident(
        om_conn, inv["ae_site_name"], inv["ae_inverter_name"], "inverter", fault_type,
        details, detected, priority=priority,
        local_site_avg_pct=latest["site_avg_cf_pct"] if latest else None)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    om_conn.execute(
        "UPDATE incident_tracker SET notes = COALESCE(notes || ' | ', '') || ? "
        "WHERE incident_id = ?",
        (f"{stamp}: opened from the orchestrator chat by {actor}: {args['reason']}",
         incident_id))
    om_conn.commit()
    out: dict[str, Any] = {"incident_id": incident_id, "priority": priority,
                           "fault_type": fault_type}
    if args.get("then_dispatch"):
        # The ticket is committed first: a failed dispatch leaves an open ticket
        # the nightly pipeline will still pick up, never a half-made one.
        try:
            out["dispatch"] = _launch(launchers.om_dispatch, "dispatch", [incident_id], actor)
        except Exception as exc:  # noqa: BLE001
            out["dispatch_error"] = f"{type(exc).__name__}: {exc}"
    return out
