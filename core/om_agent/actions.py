"""The closed action vocabulary — everything the agent is allowed to propose.

The LLM never holds a write tool. Its output is a list of these typed actions;
``core.om_agent.policy`` decides what may happen to each one and
``core.om_agent.executor`` is the only module that writes.

Nothing outside this table is executable: an unknown action is recorded with
``status='blocked'``, never ignored and never guessed at.

``max_autonomy`` is the ceiling a config CANNOT raise. ``close`` and
``auto_close`` are deliberately absent — a human closes a ticket.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

MODES = ("shadow", "propose", "auto")
_AUTONOMY_ORDER = {"shadow": 0, "propose": 1, "auto": 2}

# Money is never autonomous. Hard-coded HERE, not read from config: a tenant
# raising om-agent.json cannot make an amount-bearing action execute itself.
MONEY_ACTIONS = frozenset({
    "draft_admin_quote_approval",
    "link_ap_invoice",
})

# The only status events an agent may request. ``close``/``auto_close`` are not
# in the vocabulary at all; this is the belt-and-braces second list.
AGENT_TRANSITION_EVENTS = frozenset({"closeout_ready", "batch_timeout"})


@dataclass(frozen=True)
class ActionSpec:
    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()
    max_autonomy: str = "auto"
    description: str = ""


ACTIONS: dict[str, ActionSpec] = {
    spec.name: spec for spec in (
        ActionSpec("no_action", ("reason",), max_autonomy="auto",
                   description="Nothing should happen now; say why."),
        ActionSpec("add_note", ("text",), max_autonomy="auto",
                   description="Append a dated line to the ticket notes."),
        ActionSpec("set_followup", ("date", "reason"), max_autonomy="auto",
                   description="Wake this case again on/after a date."),
        ActionSpec("link_evidence", ("message_id", "kind"),
                   ("summary", "amount_usd", "invoice_number", "service_date",
                    "confidence", "message_date"),
                   max_autonomy="auto",
                   description="Attach a message already in the case as evidence."),
        ActionSpec("request_transition", ("event",), max_autonomy="propose",
                   description="Ask for closeout_ready or batch_timeout."),
        ActionSpec("draft_vendor_followup", ("body_paragraph",),
                   (), max_autonomy="propose",
                   description="Draft a follow-up to the ticket's vendor."),
        ActionSpec("draft_admin_quote_approval", ("amount", "quote_message_id"),
                   ("note",), max_autonomy="propose",
                   description="Draft a quote-approval request to the admin."),
        ActionSpec("link_ap_invoice", ("ap_invoice_id", "amount"),
                   ("note",), max_autonomy="propose",
                   description="Record an AP invoice against the ticket."),
        ActionSpec("escalate_to_human", ("reason",), max_autonomy="auto",
                   description="Put this case at the top of the daily email."),
    )
}


class ActionError(ValueError):
    """An action that cannot be executed as proposed."""


@dataclass
class ProposedAction:
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""
    evidence_refs: list[str] = field(default_factory=list)
    confidence: float | None = None

    def key(self) -> tuple[str, str]:
        return self.action, args_hash(self.action, self.args)


def args_hash(action: str, args: dict[str, Any]) -> str:
    blob = json.dumps({"action": action, "args": _stable(args)}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _stable(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def max_autonomy(action: str) -> str:
    spec = ACTIONS.get(action)
    if spec is None:
        return "shadow"
    if action in MONEY_ACTIONS:
        return "propose"
    return spec.max_autonomy


def clamp_mode(action: str, configured: str | None) -> str:
    """Clamp a configured mode DOWN to the action's ceiling.

    ``om-agent.json`` saying ``auto`` for a money action resolves to
    ``propose``. Anything unrecognised resolves to ``shadow`` — the most
    conservative reading, never the least.
    """
    requested = (configured or "shadow").strip().lower()
    if requested not in _AUTONOMY_ORDER:
        requested = "shadow"
    ceiling = max_autonomy(action)
    if _AUTONOMY_ORDER[requested] > _AUTONOMY_ORDER[ceiling]:
        return ceiling
    return requested


def _require_text(args: dict, key: str, limit: int) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ActionError(f"{key} must be a non-empty string")
    text = value.strip()
    if len(text) > limit:
        raise ActionError(f"{key} exceeds {limit} characters")
    return text


def validate_args(action: str, args: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalise an action's arguments. Raises ``ActionError``."""
    if action in ("close", "auto_close"):
        raise ActionError(f"{action} is never an agent action")
    spec = ACTIONS.get(action)
    if spec is None:
        raise ActionError(f"unknown action {action!r}")

    data = dict(args or {})
    for key in spec.required:
        if data.get(key) in (None, ""):
            raise ActionError(f"{action} requires {key!r}")

    clean: dict[str, Any] = {
        key: value for key, value in data.items()
        if key in spec.required or key in spec.optional
    }
    # ``incident_id`` is not an action argument — it is the SCOPE marker the
    # policy checks. Keeping it here is what lets the scope rule fire.
    if "incident_id" in data:
        clean["incident_id"] = data["incident_id"]

    if action == "no_action":
        clean["reason"] = _require_text(clean, "reason", 2000)
    elif action == "add_note":
        clean["text"] = _require_text(clean, "text", 2000)
    elif action == "escalate_to_human":
        clean["reason"] = _require_text(clean, "reason", 500)
    elif action == "set_followup":
        raw = clean.get("date")
        try:
            clean["date"] = date.fromisoformat(str(raw)).isoformat()
        except (TypeError, ValueError):
            raise ActionError(f"set_followup date must be YYYY-MM-DD, got {raw!r}")
        clean["reason"] = _require_text(clean, "reason", 500)
    elif action == "link_evidence":
        clean["message_id"] = _require_text(clean, "message_id", 200)
        clean["kind"] = _require_text(clean, "kind", 60)
        if clean.get("amount_usd") is not None:
            try:
                clean["amount_usd"] = float(clean["amount_usd"])
            except (TypeError, ValueError):
                raise ActionError("amount_usd must be a number")
    elif action == "request_transition":
        event = str(clean.get("event") or "")
        if event not in AGENT_TRANSITION_EVENTS:
            raise ActionError(
                f"event {event!r} is not an agent event; allowed: "
                f"{sorted(AGENT_TRANSITION_EVENTS)}")
        clean["event"] = event
    elif action == "draft_vendor_followup":
        clean["body_paragraph"] = _require_text(clean, "body_paragraph", 4000)
        # No ``subject``: it comes from the vendor-subject helper, never from
        # the model (an unknown key is dropped by the schema filter above).

    if action in MONEY_ACTIONS:
        try:
            amount = float(clean.get("amount"))
        except (TypeError, ValueError):
            raise ActionError(f"{action} requires a numeric amount")
        if amount <= 0:
            raise ActionError(f"{action} amount must be positive")
        clean["amount"] = amount
        if action == "draft_admin_quote_approval":
            clean["quote_message_id"] = _require_text(clean, "quote_message_id", 200)
        if action == "link_ap_invoice":
            try:
                clean["ap_invoice_id"] = int(clean.get("ap_invoice_id"))
            except (TypeError, ValueError):
                raise ActionError("link_ap_invoice requires an integer ap_invoice_id")

    return clean


def parse_proposals(payload: Any) -> list[ProposedAction]:
    """Turn the model's JSON into ``ProposedAction``s.

    Malformed entries are kept (with their raw action name) so the caller can
    record them as ``blocked`` — what the model tried is evidence.
    """
    if isinstance(payload, dict):
        payload = payload.get("actions") or payload.get("proposals") or []
    if not isinstance(payload, list):
        return []
    out: list[ProposedAction] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        confidence = item.get("confidence")
        out.append(ProposedAction(
            action=str(item.get("action") or "").strip(),
            args=item.get("args") if isinstance(item.get("args"), dict) else {},
            rationale=str(item.get("rationale") or "")[:2000],
            evidence_refs=[str(r) for r in (item.get("evidence_refs") or [])][:10],
            confidence=(float(confidence)
                        if isinstance(confidence, (int, float)) else None),
        ))
    return out

