"""The deterministic policy gate — plain Python, no LLM.

Every proposed action passes through here before anything is recorded or
executed. The model's output is untrusted input: it may have been steered by a
vendor email, it may hallucinate a recipient, it may ask to close a ticket.
This module is the rule set that decides what is allowed, and it is the ONLY
place those rules live.

Rules, in order:

1. the action must be in the closed vocabulary;
2. its arguments must satisfy the action's schema;
3. it may not target a different incident than the run was opened for;
4. every evidence reference must exist in the case file, and so must the
   message / AP invoice an action actually targets;
5. a vendor draft may not name its own recipient — the executor derives it from
   ``vendor_contacts``;
6. a status transition must be legal from the ticket's CURRENT status, computed
   without writing;
7. the same (action, args) must not already be live for this ticket;
8. the configured mode is clamped to the action's ceiling (money never auto).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .actions import (
    ActionError,
    ProposedAction,
    args_hash,
    clamp_mode,
    validate_args,
)


@dataclass
class Decision:
    allowed: bool
    mode: str
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    blocked_reason: str = ""
    args_hash: str = ""


def ap_invoice_in_case(case, ap_invoice_id) -> dict | None:
    """The AP row the case file holds for this vendor, or None.

    The case reads ``ap_db.invoices`` by the ASSIGNED vendor's name, so a row
    found here exists and belongs to this ticket's vendor.
    """
    for row in (getattr(case, "costs", None) or {}).get("ap_invoices") or []:
        if str(row.get("id")) == str(ap_invoice_id):
            return row
    return None


_RECIPIENT_KEYS = ("to", "recipient", "recipients", "email", "email_to", "cc", "bcc")


def evaluate(proposed: ProposedAction, *, case, config: dict,
             existing_live: set[tuple[str, str]] | None = None) -> Decision:
    """Decide what may happen to one proposed action."""
    action = proposed.action
    mode = clamp_mode(action, (config.get("modes") or {}).get(action)
                      or config.get("default_mode"))

    try:
        args = validate_args(action, proposed.args)
    except ActionError as exc:
        return Decision(False, "shadow", action, {}, str(exc),
                        args_hash(action, proposed.args or {}))

    # 3. incident scope — an action cannot reach another ticket.
    claimed = args.get("incident_id")
    if claimed is not None and str(claimed) != str(case.incident_id):
        return Decision(False, "shadow", action, args,
                        f"action targets incident {claimed}, not {case.incident_id}",
                        args_hash(action, args))

    # 4. evidence must be in the case (a model cannot cite what it was not shown).
    known = case.evidence_ids()
    missing = [r for r in proposed.evidence_refs if r not in known]
    if missing:
        return Decision(False, "shadow", action, args,
                        f"evidence not present in the case file: {missing[:5]}",
                        args_hash(action, args))

    # 4b. an action's own target must be in the case too. ``evidence_refs`` is
    # the model's CITATION; ``message_id`` / ``ap_invoice_id`` is what actually
    # gets written, and nothing tied it to the case.
    if action == "link_evidence" and not any(
            r.data.get("message_id") == args["message_id"] for r in case.thread):
        # The THREAD, specifically: the executor links a message it can read
        # from the thread. A message that is only already-linked evidence or a
        # dispatch row passed the policy and then failed on approval.
        return Decision(False, "shadow", action, args,
                        f"message {args['message_id']!r} is not in the case's "
                        "mail thread", args_hash(action, args))
    if action == "link_ap_invoice":
        invoice = ap_invoice_in_case(case, args["ap_invoice_id"])
        if invoice is None:
            return Decision(False, "shadow", action, args,
                            f"AP invoice {args['ap_invoice_id']} is not among this "
                            "vendor's invoices in the case file", args_hash(action, args))
        due = invoice.get("amount_due")
        if due is not None and abs(float(due) - float(args["amount"])) > 0.01:
            return Decision(False, "shadow", action, args,
                            f"amount {args['amount']} does not match AP invoice "
                            f"{args['ap_invoice_id']} (amount_due {due})",
                            args_hash(action, args))

    # 5. the recipient is never model output.
    if action == "draft_vendor_followup":
        injected = [k for k in _RECIPIENT_KEYS if k in (proposed.args or {})]
        if injected:
            return Decision(False, "shadow", action, args,
                            f"recipient must come from vendor_contacts, not the "
                            f"model (got {injected})", args_hash(action, args))
        assigned = (case.vendor or {}).get("assigned") or {}
        if not assigned.get("dispatch_email"):
            return Decision(False, "shadow", action, args,
                            "no vendor dispatch address on record", args_hash(action, args))

    # 6. a transition must be legal RIGHT NOW.
    if action == "request_transition":
        problem = _transition_problem(case, args["event"])
        if problem:
            return Decision(False, "shadow", action, args, problem,
                            args_hash(action, args))

    # 7. duplicate suppression against live proposals.
    digest = args_hash(action, args)
    if existing_live and (action, digest) in existing_live:
        return Decision(False, "shadow", action, args,
                        "an identical proposal is already live for this ticket", digest)

    # 8. a closed ticket is not acted on.
    if case.is_closed and action not in ("no_action", "escalate_to_human"):
        return Decision(False, "shadow", action, args,
                        f"ticket is {case.status}", digest)

    return Decision(True, mode, action, args, "", digest)


def _transition_problem(case, event: str) -> str:
    """Compute the plan without writing; return why it is illegal, or ''."""
    from core.incident_state import IllegalTransition, _plan

    try:
        _plan(event, case.status, case.ticket, "")
    except IllegalTransition as exc:
        return f"{event} is not legal from {case.status}: {exc}"
    return ""
