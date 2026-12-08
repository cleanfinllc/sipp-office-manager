"""The only module that writes on the agent's behalf.

The LLM proposes; this executor records or performs. It is the single import
site for ``incident_state.transition`` and ``db_items.create_draft_once``
inside the agent, which is what makes the no-write-tools rule checkable
(``tests/unit/test_om_agent_no_send.py`` scans for exactly that).

Execution is per-item inside a SAVEPOINT: one failed action marks its own
proposal ``failed`` and the rest of the case continues.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import structlog

from core.db_items import create_draft_once, per_item
from core.incident_state import IllegalTransition, transition

from .actions import args_hash

logger = structlog.get_logger(__name__)

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "modules" / "om-manager" / "scripts"


# ── Run bookkeeping ─────────────────────────────────────────────────────────

#: ``agent_runs.error`` of a run that never got an answer from the model. Such a
#: run decided nothing, so it must be retryable: it used to hold its trigger key
#: forever while the mail cursor moved on, losing the event for good.
LLM_UNAVAILABLE = "no usable JSON from the model"

#: ``agent_runs.error`` prefix of a run that crashed (an exception, not a
#: verdict). Retryable like LLM_UNAVAILABLE, so one bad case cannot lose its
#: event — and cannot abort the whole poll either.
CRASH_PREFIX = "crash: "

#: An in-flight row older than this is a crashed run, not a running one.
STALE_RUN_MINUTES = 15

#: Re-claims stop here. Bounded by COUNT, because a re-claim resets started_at.
MAX_ATTEMPTS = 5

_RECLAIMABLE = (
    "    agent_runs.status = 'queued' "
    " OR (agent_runs.status IN ('degraded', 'failed') "
    "     AND (agent_runs.error = ? OR agent_runs.error LIKE ?) "
    "     AND agent_runs.attempts < ?) "
    " OR (agent_runs.status = 'running' AND agent_runs.finished_at IS NULL "
    "     AND agent_runs.started_at < NOW() - make_interval(mins => ?) "
    "     AND agent_runs.attempts < ?)"
)


def _reclaim_params() -> tuple:
    return (LLM_UNAVAILABLE, CRASH_PREFIX + "%", MAX_ATTEMPTS,
            STALE_RUN_MINUTES, MAX_ATTEMPTS)


def start_run(conn, *, incident_id: int, trigger: str, trigger_key: str,
              case_hash: str, model: str = "", prompt_hash: str = "") -> int | None:
    """Insert the run; return its id, or None when this trigger already ran.

    The UNIQUE (incident_id, trigger, trigger_key) constraint IS the
    idempotency guarantee. A row is re-claimable only when it decided nothing:
    ``queued`` (a dashboard run waiting for its worker), a run the model never
    answered (``LLM_UNAVAILABLE``), a crash (``CRASH_PREFIX``), or a stale
    ``running`` row — each up to ``MAX_ATTEMPTS``. A queued row's first real
    start is not counted as a retry.
    """
    row = conn.execute(
        "INSERT INTO agent_runs (incident_id, trigger, trigger_key, case_hash, "
        "                        model, prompt_hash, status) "
        "VALUES (?, ?, ?, ?, ?, ?, 'running') "
        "ON CONFLICT (incident_id, trigger, trigger_key) DO UPDATE "
        "   SET case_hash = EXCLUDED.case_hash, model = EXCLUDED.model, "
        "       prompt_hash = EXCLUDED.prompt_hash, status = 'running', "
        "       error = NULL, started_at = NOW(), finished_at = NULL, "
        "       attempts = agent_runs.attempts "
        "                  + CASE WHEN agent_runs.status = 'queued' THEN 0 ELSE 1 END "
        " WHERE " + _RECLAIMABLE +
        " RETURNING run_id",
        (incident_id, trigger, str(trigger_key), case_hash, model, prompt_hash,
         *_reclaim_params())
    ).fetchone()
    return row["run_id"] if row else None


def queue_run(conn, *, incident_id: int, trigger: str, trigger_key: str) -> int | None:
    """Record a run BEFORE its worker exists (the dashboard's async Ask agent).

    The worker (a Cloud Run job or a local subprocess) writes its own row
    seconds later; recording ``queued`` first is what lets the in-flight guard
    and the status poller see the run immediately. ``start_run`` re-claims it.
    """
    row = conn.execute(
        "INSERT INTO agent_runs (incident_id, trigger, trigger_key, status) "
        "VALUES (?, ?, ?, 'queued') "
        "ON CONFLICT (incident_id, trigger, trigger_key) DO NOTHING RETURNING run_id",
        (incident_id, trigger, str(trigger_key))).fetchone()
    return row["run_id"] if row else None


def record_crash(conn, *, incident_id: int, trigger: str, trigger_key: str,
                 error: str) -> None:
    """A case that raised before or during its run: a retryable ``failed`` row.

    Never overwrites a run that finished with a verdict (``ok``, or a degraded
    run that is not a crash/unavailable one).
    """
    message = (CRASH_PREFIX + error)[:1000]
    conn.execute(
        "INSERT INTO agent_runs (incident_id, trigger, trigger_key, status, error, "
        "                        finished_at) "
        "VALUES (?, ?, ?, 'failed', ?, NOW()) "
        "ON CONFLICT (incident_id, trigger, trigger_key) DO UPDATE "
        "   SET status = 'failed', error = EXCLUDED.error, finished_at = NOW(), "
        # A crash BEFORE start_run (building the case) never passed through the
        # counter there, so it stayed at 1 and was retried for the whole 48 h
        # window instead of MAX_ATTEMPTS. A queued row's first attempt is
        # already the 1 it was created with.
        "       attempts = agent_runs.attempts "
        "                  + CASE WHEN agent_runs.status = 'queued' THEN 0 ELSE 1 END "
        " WHERE agent_runs.status IN ('queued', 'running') "
        "    OR (agent_runs.status IN ('degraded', 'failed') "
        "        AND (agent_runs.error = ? OR agent_runs.error LIKE ?))",
        (incident_id, trigger, str(trigger_key), message,
         LLM_UNAVAILABLE, CRASH_PREFIX + "%"))


def finish_queued(conn, *, incident_id: int, trigger: str, trigger_key: str,
                  reason: str) -> None:
    """Close a dashboard run's ``queued`` row when its worker declined to run.

    The route writes the row before the worker exists. A worker that exits
    without claiming it (the agent is disabled in om-agent.json) used to leave it
    ``queued``, so the status endpoint reported "never started" ten minutes later
    when the run had started and been refused. Touches only a ``queued`` row.
    """
    conn.execute(
        "UPDATE agent_runs SET status = 'failed', error = ?, finished_at = NOW() "
        " WHERE incident_id = ? AND trigger = ? AND trigger_key = ? "
        "   AND status = 'queued'",
        (f"skipped: {reason}"[:1000], incident_id, trigger, str(trigger_key)))


def finish_run(conn, run_id: int, *, status: str, error: str = "",
               usage: dict | None = None) -> None:
    usage = usage or {}
    conn.execute(
        "UPDATE agent_runs SET status = ?, error = ?, finished_at = NOW(), "
        "       model = COALESCE(NULLIF(?, ''), model), "
        "       prompt_tokens = COALESCE(?, prompt_tokens), "
        "       output_tokens = COALESCE(?, output_tokens), "
        "       thought_tokens = COALESCE(?, thought_tokens) "
        "WHERE run_id = ?",
        (status, error or None, usage.get("model") or "",
         usage.get("prompt_tokens"), usage.get("output_tokens"),
         usage.get("thought_tokens"), run_id))


def open_proposal_keys(conn, incident_id: int,
                       run_id: int | None = None) -> set[tuple[str, str]]:
    """``(action, args_hash)`` that must not be proposed again.

    Live proposals (pending / shadow) for the ticket, plus anything THIS run
    already executed: a re-claimed run (crashed, or stale) re-runs the case,
    and without this an auto action it had already performed — a note, a
    follow-up date — would be performed twice.
    """
    rows = conn.execute(
        "SELECT action, args_hash FROM agent_proposals "
        "WHERE incident_id = ? AND (status IN ('pending', 'shadow') "
        "      OR (run_id = ? AND status = 'executed'))",
        (incident_id, run_id if run_id is not None else -1)).fetchall()
    return {(r["action"], r["args_hash"]) for r in rows}


def record_proposal(conn, *, run_id: int | None, incident_id: int, decision,
                    proposed, status: str, result: dict | None = None) -> int:
    row = conn.execute(
        "INSERT INTO agent_proposals (run_id, incident_id, action, args, args_hash, "
        "                             rationale, evidence_refs, confidence, mode, "
        "                             status, blocked_reason, executed_at, result) "
        "VALUES (?, ?, ?, ?::jsonb, ?, ?, ?::jsonb, ?, ?, ?, ?, "
        "        CASE WHEN ? THEN NOW() ELSE NULL END, ?::jsonb) "
        "RETURNING proposal_id",
        (run_id, incident_id, decision.action,
         json.dumps(decision.args or {}),
         decision.args_hash or args_hash(decision.action, decision.args or {}),
         getattr(proposed, "rationale", "") or None,
         json.dumps(getattr(proposed, "evidence_refs", []) or []),
         getattr(proposed, "confidence", None),
         decision.mode, status, decision.blocked_reason or None,
         status == "executed",
         json.dumps(result) if result is not None else None)
    ).fetchone()
    return row["proposal_id"]


def decide_and_execute(conn, *, case, decision, proposed, run_id: int | None,
                       provider=None, config: dict | None = None) -> dict:
    """Record, queue or execute ONE action, per the resolved mode.

    The mode is RE-CLAMPED here to the action's ceiling. The policy clamps too,
    but the executor must not trust whoever built the Decision: a hand-built
    ``Decision(mode="auto")`` for a money action executed an AP link in the
    review's probe. Money stops at ``propose`` in code, at the last writer.
    """
    from .actions import clamp_mode
    decision.mode = clamp_mode(decision.action, decision.mode)
    if not decision.allowed:
        pid = record_proposal(conn, run_id=run_id, incident_id=case.incident_id,
                              decision=decision, proposed=proposed, status="blocked")
        conn.commit()
        return {"proposal_id": pid, "status": "blocked",
                "reason": decision.blocked_reason}

    if decision.mode == "shadow":
        pid = record_proposal(conn, run_id=run_id, incident_id=case.incident_id,
                              decision=decision, proposed=proposed, status="shadow")
        conn.commit()
        return {"proposal_id": pid, "status": "shadow"}

    if decision.mode == "propose":
        pid = record_proposal(conn, run_id=run_id, incident_id=case.incident_id,
                              decision=decision, proposed=proposed, status="pending")
        conn.commit()
        return {"proposal_id": pid, "status": "pending"}

    # auto: execute inside a savepoint, then mark the outcome.
    pid = record_proposal(conn, run_id=run_id, incident_id=case.incident_id,
                          decision=decision, proposed=proposed, status="pending")
    conn.commit()
    item = _guarded(conn, decision.action, f"agent_action_{decision.action}",
                    lambda: _execute(decision.action, decision.args, case=case,
                                     conn=conn, provider=provider,
                                     config=config or {}))
    result = item.result
    conn.commit()
    if item.error is not None:
        conn.execute(
            "UPDATE agent_proposals SET status = 'failed', result = ?::jsonb "
            "WHERE proposal_id = ?",
            (json.dumps({"error": f"{type(item.error).__name__}: {item.error}"}), pid))
        conn.commit()
        return {"proposal_id": pid, "status": "failed",
                "error": f"{type(item.error).__name__}: {item.error}"}

    conn.execute(
        "UPDATE agent_proposals SET status = 'executed', executed_at = NOW(), "
        "       result = ?::jsonb WHERE proposal_id = ?",
        (json.dumps(result or {}), pid))
    conn.commit()
    return {"proposal_id": pid, "status": "executed", "result": result}


def approve_and_execute(conn, *, proposal_row, case, provider=None,
                        config: dict | None = None) -> dict:
    """Execute a human-approved proposal with the policy re-checked NOW."""
    from .actions import ProposedAction
    from .policy import evaluate

    args = proposal_row.get("edited_args") or proposal_row.get("args") or {}
    if isinstance(args, str):
        args = json.loads(args)
    proposed = ProposedAction(action=proposal_row["action"], args=args,
                              rationale=proposal_row.get("rationale") or "")
    decision = evaluate(proposed, case=case, config=config or {}, existing_live=set())
    # A human approved this, and the case may have moved since: re-running the
    # policy is what catches "the ticket closed meanwhile". Never execute what
    # the policy now blocks.
    decision.mode = "auto"
    return decide_and_execute(conn, case=case, decision=decision,
                              proposed=proposed, run_id=proposal_row.get("run_id"),
                              provider=provider, config=config)


def execute_approved(conn, *, proposal_row, case, provider=None,
                     config: dict | None = None) -> dict:
    """Execute an APPROVED proposal IN PLACE (the human's row, not a copy).

    The policy is re-checked now: the case may have moved while the proposal
    sat in the queue (a closed ticket, a duplicate already acted on). If the
    policy now blocks it, the row is marked ``blocked`` with the reason — it is
    never silently executed.
    """
    from .actions import ProposedAction
    from .policy import evaluate

    args = proposal_row.get("edited_args") or proposal_row.get("args") or {}
    if isinstance(args, str):
        args = json.loads(args)
    proposed = ProposedAction(action=proposal_row["action"], args=args,
                              rationale=proposal_row.get("rationale") or "")
    decision = evaluate(proposed, case=case, config=config or {}, existing_live=None)
    pid = proposal_row["proposal_id"]

    if not decision.allowed:
        conn.execute(
            "UPDATE agent_proposals SET status = 'blocked', blocked_reason = ?, "
            "       decided_at = NOW() WHERE proposal_id = ?",
            (decision.blocked_reason, pid))
        conn.commit()
        return {"proposal_id": pid, "status": "blocked",
                "reason": decision.blocked_reason}

    item = _guarded(conn, decision.action, f"agent_approved_{decision.action}",
                    lambda: _execute(decision.action, decision.args, case=case,
                                     conn=conn, provider=provider,
                                     config=config or {}))
    result = item.result
    conn.commit()

    if item.error is not None:
        conn.execute(
            "UPDATE agent_proposals SET status = 'failed', result = ?::jsonb "
            "WHERE proposal_id = ?",
            (json.dumps({"error": f"{type(item.error).__name__}: {item.error}"}), pid))
        conn.commit()
        return {"proposal_id": pid, "status": "failed",
                "error": f"{type(item.error).__name__}: {item.error}"}

    conn.execute(
        "UPDATE agent_proposals SET status = 'executed', executed_at = NOW(), "
        "       args = ?::jsonb, args_hash = ?, result = ?::jsonb "
        "WHERE proposal_id = ?",
        (json.dumps(decision.args), decision.args_hash,
         json.dumps(result or {}), pid))
    conn.commit()
    return {"proposal_id": pid, "status": "executed", "result": result}


# ── Execution ───────────────────────────────────────────────────────────────

#: Actions that go through ``create_draft_once``, which COMMITS TWICE by design
#: (the pending row is durable before the draft exists). A SAVEPOINT around it
#: is destroyed by that first commit, so ``RELEASE SAVEPOINT`` then failed with
#: "savepoint does not exist" and every draft action reported ``failed``.
_COMMITS_ITSELF = frozenset({"draft_vendor_followup", "draft_admin_quote_approval"})


def _guarded(conn, action: str, name: str, fn):
    """Run ``fn`` so one failure marks its own proposal and nothing else.

    Ordinary actions get a SAVEPOINT (``per_item``). Draft actions own their
    transaction handling (see ``_COMMITS_ITSELF``); a failure there is caught and
    the connection rolled back to a usable state instead.
    """
    out = SimpleNamespace(result=None, error=None)
    if action in _COMMITS_ITSELF:
        try:
            out.result = fn()
        except Exception as exc:  # noqa: BLE001
            out.error = exc
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
        return out
    with per_item(conn, name) as item:
        out.result = fn()
    out.error = item.error
    return out


def _execute(action: str, args: dict[str, Any], *, case, conn, provider,
             config: dict) -> dict:
    if action == "no_action":
        return {"did": "nothing"}
    if action == "add_note":
        return _add_note(conn, case, args)
    if action == "set_followup":
        return _set_followup(conn, case, args)
    if action == "link_evidence":
        return _link_evidence(conn, case, args)
    if action == "request_transition":
        return _request_transition(conn, case, args)
    if action == "draft_vendor_followup":
        return _draft_vendor_followup(conn, case, args, provider)
    if action == "draft_admin_quote_approval":
        return _draft_admin_quote_approval(conn, case, args, provider)
    if action == "link_ap_invoice":
        return _link_ap_invoice(conn, case, args)
    if action == "escalate_to_human":
        # The proposal row IS the escalation; the daily email reads it.
        return {"did": "flagged for the daily email"}
    raise ValueError(f"no executor for {action!r}")


def _add_note(conn, case, args) -> dict:
    from datetime import date
    line = f"[agent {date.today().isoformat()}] {args['text']}"
    conn.execute(
        "UPDATE incident_tracker "
        "SET notes = COALESCE(notes || ' | ', '') || ?, updated_at = CURRENT_TIMESTAMP "
        "WHERE incident_id = ?", (line, case.incident_id))
    return {"note": line}


def _set_followup(conn, case, args) -> dict:
    conn.execute(
        "UPDATE incident_tracker SET follow_up_at = ?, follow_up_reason = ?, "
        "       updated_at = CURRENT_TIMESTAMP WHERE incident_id = ?",
        (args["date"], args["reason"], case.incident_id))
    return {"follow_up_at": args["date"], "reason": args["reason"]}


def _link_evidence(conn, case, args) -> dict:
    """Attach an in-case message via the script that owns the evidence rules."""
    from core.script_loader import load_script

    mod = load_script(_SCRIPTS / "7-vendor-correspondence.py")
    message_id = args["message_id"]
    found = next((r.data for r in case.thread
                  if r.data.get("message_id") == message_id), None)
    if found is None:
        raise ValueError(f"message {message_id} is not in the case file")
    msg = SimpleNamespace(
        message_id=message_id,
        thread_id=case.ticket.get("gmail_thread_id"),
        from_=found.get("from") or "",
        subject=found.get("subject") or "",
    )
    vendor = (case.vendor.get("assigned") or {}).copy()
    vendor.setdefault("vendor_id", case.ticket.get("vendor_id"))
    fields = {k: args.get(k) for k in
              ("message_date", "service_date", "invoice_number", "amount_usd",
               "summary", "confidence") if args.get(k) is not None}
    # The message's date comes from the CASE RECORD, never from the model: the
    # "dispatched before the message" rule decides confirmation from it, and a
    # model-supplied date could confirm a ticket from an older report.
    fields["message_date"] = found.get("date") or None
    recorded = mod.record_evidence(conn, case.ticket, msg, args["kind"], vendor, fields)
    # The agent sees one thread, not every telemetry ticket the same mail could
    # belong to, so it records evidence and the thread link but never CONFIRMS a
    # ticket (the single-candidate rule lives in 7-vendor-correspondence).
    changed = mod.apply_effects(conn, case.ticket, msg, args["kind"], fields,
                                allow_confirm=False)
    return {"recorded": bool(recorded), "effects": changed}


def _request_transition(conn, case, args) -> dict:
    try:
        status = transition(conn, case.ticket, args["event"], note="agent proposal")
    except IllegalTransition as exc:
        raise ValueError(str(exc)) from exc
    return {"event": args["event"], "status": status}


def _vendor_subject(case, args) -> str:
    """Vendor-facing subject. No internal prefix, ever (structural rule)."""
    from datetime import date
    fault = case.ticket.get("fault_type") or "site issue"
    return (f"O&M Follow-up — {case.site_name} — "
            f"{case.ticket.get('ae_inverter_name') or 'site'} — {fault} "
            f"[{date.today().isoformat()}] [TKT-{case.incident_id}]")


def _draft_vendor_followup(conn, case, args, provider) -> dict:
    if provider is None:
        raise ValueError("no mail provider — cannot create a draft")
    vendor = (case.vendor.get("assigned") or {})
    to = vendor.get("dispatch_email")
    if not to:
        raise ValueError("no dispatch address on the assigned vendor")
    subject = _vendor_subject(case, args)   # never model output
    body = (f"{args['body_paragraph']}\n\n"
            f"Site: {case.site_name}\n"
            f"Equipment: {case.ticket.get('ae_inverter_name') or 'site'}\n"
            f"Ticket: {case.incident_id}\n")
    outcome = create_draft_once(
        conn, provider, case.incident_id, "agent_followup",
        to=to, subject=subject, body=body, mode="draft",
        notes="drafted by the O&M case agent; a human sends it")
    return {"draft_id": outcome.draft_id, "to": to,
            "created": getattr(outcome, "created", True)}


def _draft_admin_quote_approval(conn, case, args, provider) -> dict:
    """Reuse the thread monitor's approval composer, then draft it to the admin."""
    from core.config_loader import get_config
    from core.script_loader import load_script

    from core.mail_recipients import internal_report_to
    # om-config never carried admin_email in a real tenant, so reading it there
    # made every approved quote-approval proposal raise. The approval goes where
    # every other admin notice goes (company-profile notification_email).
    admin = ((get_config("om-config") or {}).get("admin_email")
             or internal_report_to() or "")
    if not admin:
        raise ValueError("no notification_email/admin_email configured — "
                         "cannot draft an approval")
    mod = load_script(_SCRIPTS / "4-monitor-threads.py")
    vendor = case.vendor.get("assigned") or {}
    quote_id = args.get("quote_message_id")
    reply = next((r.data.get("body") for r in reversed(case.thread)
                  if r.data.get("message_id") == quote_id), "")
    composed = mod.compose_approval_draft(
        case.ticket, vendor, float(args["amount"]), reply or "", mod.CONFIG)
    if isinstance(composed, tuple):
        subject, body = composed[0], composed[1]
    elif isinstance(composed, dict):
        subject, body = composed.get("subject", ""), composed.get("body", "")
    else:
        subject, body = str(composed), ""
    outcome = create_draft_once(
        conn, provider, case.incident_id, "agent_quote_approval",
        to=admin, subject=subject, body=body, mode="draft", sign_body=False,
        notes="drafted by the O&M case agent for human approval")
    return {"draft_id": outcome.draft_id, "to": admin}


def _link_ap_invoice(conn, case, args) -> dict:
    """Record the invoice as evidence + a ticket note. NEVER touches ap_db.

    The number and amount come from the AP row the case holds, not from the
    model: the model's ``amount`` was only ever a claim the policy checked.
    """
    from datetime import date

    from .policy import ap_invoice_in_case

    ap_id = args["ap_invoice_id"]
    row = ap_invoice_in_case(case, ap_id)
    if row is None:
        raise ValueError(f"AP invoice {ap_id} is not in the case file")
    number = str(row.get("invoice_number") or "")
    amount = row.get("amount_due")
    amount = float(amount) if amount is not None else float(args["amount"])
    summary = (args.get("note") or f"AP invoice {number or ap_id} linked by agent")[:300]
    message_id = f"ap:{ap_id}"          # cannot collide with a Gmail/Graph id
    conn.execute(
        "INSERT INTO incident_evidence (incident_id, message_id, kind, vendor_id, "
        "        sender, subject, invoice_number, amount_usd, summary, confidence) "
        "VALUES (?, ?, 'invoice', ?, 'ap_db', ?, ?, ?, ?, 0.5) "
        "ON CONFLICT (incident_id, message_id) DO NOTHING",
        (case.incident_id, message_id, case.ticket.get("vendor_id"),
         f"AP invoice {number or ap_id}", number or None, amount, summary))
    note = (f"[agent {date.today().isoformat()}] linked AP invoice "
            f"{number or ap_id} (ap id {ap_id}) ${amount:,.2f}")
    conn.execute(
        "UPDATE incident_tracker "
        "SET notes = COALESCE(notes || ' | ', '') || ?, updated_at = CURRENT_TIMESTAMP "
        "WHERE incident_id = ?", (note, case.incident_id))
    return {"evidence_message_id": message_id, "invoice_number": number,
            "amount_usd": amount}
