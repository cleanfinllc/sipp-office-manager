"""The orchestrator's closed action vocabulary.

Same contract as the O&M case agent (``core/om_agent/actions.py``): the model
and the recipes produce TYPED proposals; ``policy.py`` decides; ``executor.py``
is the only module that acts. An action outside this table is recorded as
blocked, never guessed at.

Autonomy ceiling is ``propose`` for EVERY action, hard-coded here: a chat
request is a person asking, and the approval click is that person deciding.
``config/orchestrator.json`` may lower an action to ``shadow`` (recorded, no
Approve button) but cannot raise anything to ``auto``.

The vocabulary is deliberately narrow. Each entry REUSES the platform's own
writer rather than adding one:

* ``create_ticket``   -> ``1-parse-alsoEnergy.create_incident`` (the CF ticket
  writer), optionally followed by a scoped dispatch;
* ``dispatch_incidents`` -> ``3-dispatch.py --dispatch-incident`` via the O&M
  job, which promotes and drafts (drafts only — vendor mail is never sent);
* ``run_case_agent``  -> the case agent's own run for one ticket, which then
  proposes follow-ups under ITS policy (no new mail path here);
* ``run_agent``       -> hands off to the dashboard's Run modal, whose
  ``/api/execute`` keeps its own admin gate and flag validation.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

MODES = ("shadow", "propose")
CEILING = "propose"


@dataclass(frozen=True)
class ActionSpec:
    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()
    roles: tuple[str, ...] = ("admin",)
    description: str = ""


ACTIONS: dict[str, ActionSpec] = {s.name: s for s in (
    ActionSpec("create_ticket", ("inverter_id", "reason"), ("then_dispatch",),
               roles=("admin", "field_ops"),
               description="Open an O&M ticket for a flagged inverter with no open "
                           "ticket; optionally dispatch it (vendor draft)."),
    ActionSpec("dispatch_incidents", ("incident_ids",), ("reason",),
               roles=("admin", "field_ops"),
               description="Dispatch MONITORING / BATCH_QUEUE tickets now "
                           "(creates vendor drafts; nothing is sent)."),
    ActionSpec("run_case_agent", ("incident_id",), ("reason",),
               roles=("admin", "field_ops"),
               description="Have the O&M case agent review a ticket now; it proposes "
                           "follow-ups/escalations in the O&M Agent panel."),
    ActionSpec("run_agent", ("agent",), ("flags", "reason"),
               roles=("admin",),
               description="Open the Run dialog for an agent with these flags."),
)}


class ActionError(ValueError):
    """An action that cannot be executed as proposed."""


@dataclass
class ProposedAction:
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""
    label: str = ""

    def key(self) -> tuple[str, str]:
        return self.action, args_hash(self.action, self.args)


def _stable(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def args_hash(action: str, args: dict[str, Any]) -> str:
    blob = json.dumps({"action": action, "args": _stable(args or {})}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _positive_int(value, name: str) -> int:
    if isinstance(value, bool):
        raise ActionError(f"{name} must be a positive integer")
    try:
        out = int(str(value).strip())
    except (TypeError, ValueError):
        raise ActionError(f"{name} must be a positive integer") from None
    if out <= 0 or str(out) != str(value).strip().lstrip("+"):
        raise ActionError(f"{name} must be a positive integer")
    return out


def validate_args(action: str, args: dict[str, Any] | None) -> dict[str, Any]:
    """Normalised arguments, or :class:`ActionError`. Unknown keys are refused."""
    spec = ACTIONS.get(action)
    if spec is None:
        raise ActionError(f"unknown action {action!r}")
    args = dict(args or {})
    unknown = set(args) - set(spec.required) - set(spec.optional)
    if unknown:
        raise ActionError(f"{action}: unexpected argument(s) {sorted(unknown)}")
    missing = [k for k in spec.required if args.get(k) in (None, "", [])]
    if missing:
        raise ActionError(f"{action}: missing {missing}")
    out: dict[str, Any] = {}
    if action == "create_ticket":
        out["inverter_id"] = _positive_int(args["inverter_id"], "inverter_id")
        out["reason"] = str(args["reason"])[:500]
        out["then_dispatch"] = bool(args.get("then_dispatch", False))
    elif action == "dispatch_incidents":
        ids = args["incident_ids"]
        if not isinstance(ids, (list, tuple)):
            ids = [ids]
        out["incident_ids"] = sorted({_positive_int(i, "incident_ids") for i in ids})
        if len(out["incident_ids"]) > 25:
            raise ActionError("dispatch_incidents: at most 25 tickets at once")
    elif action == "run_case_agent":
        out["incident_id"] = _positive_int(args["incident_id"], "incident_id")
    elif action == "run_agent":
        agent = str(args["agent"]).strip()
        if not agent.replace("_", "").isalnum():
            raise ActionError("run_agent: agent must be an agent key")
        flags = args.get("flags") or {}
        if not isinstance(flags, dict):
            raise ActionError("run_agent: flags must be an object")
        out["agent"] = agent
        out["flags"] = {str(k): v for k, v in flags.items()}
    if args.get("reason") and "reason" not in out:
        out["reason"] = str(args["reason"])[:500]
    return out


def clamp_mode(configured: str | None) -> str:
    """``shadow`` or ``propose``; anything else (``auto`` included) resolves
    to ``propose`` at most and unrecognised values to ``shadow``."""
    requested = (configured or CEILING).strip().lower()
    if requested == "auto":
        return CEILING
    return requested if requested in MODES else "shadow"
