"""Replay evaluation: did the agent propose what actually happened?

History is messy — "what happened" is sometimes a human doing the wrong thing
late. This module compares, and labels the cases where reality itself is
suspect, so the report does not reward the agent for imitating a mistake.

Pure functions only (no DB, no LLM): ``scripts/eval_om_agent.py`` supplies the
decision points and a ``run_fn(as_of) -> (actions, tokens)``, so the harness
itself is testable with a fake model in CI.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

# How a recorded row maps into the agent's action vocabulary.
REALITY_ACTIONS = {
    "dispatch": "draft_vendor_followup",
    "agent_followup": "draft_vendor_followup",
    "follow_up": "draft_vendor_followup",
    "escalation": "escalate_to_human",
    "quote_received": "escalate_to_human",
    "approval_request": "draft_admin_quote_approval",
    "completion": "request_transition",
    "service_report": "request_transition",
    "invoice": "link_ap_invoice",
    "payment": "link_ap_invoice",
    "close": "request_transition",
    # The labels 3-dispatch actually writes to dispatch_log (production,
    # 2026-11-12). The map above was written to guessed names, so no real
    # dispatch ever became a decision point. An "escalation_draft" is the
    # chase e-mail TO THE VENDOR ("we have not received a response"), i.e. a
    # vendor follow-up, not an escalation to a human. The daily status and
    # batch-summary sends are admin reports about many tickets, not a decision
    # on this one, and stay unmapped.
    "dispatch_draft": "draft_vendor_followup",
    "redispatch_draft": "draft_vendor_followup",
    "visit_addon_draft": "draft_vendor_followup",
    "escalation_draft": "draft_vendor_followup",
    "closeout_draft": "request_transition",
}

# Reality labels that are probably a human doing the wrong thing late. They are
# reported separately and NEVER used to tune the prompt.
REALITY_SUSPECT = {
    "closed_without_dispatch": "closed with no dispatch and no confirmation",
    "stale_batch_queue": "sat in BATCH_QUEUE past the 14-day timeout",
    "no_action_for_14d": "no dispatch, no note, no follow-up for 14+ days",
}


@dataclass
class DecisionPoint:
    incident_id: int
    as_of: str
    reality_action: str
    reality_suspect: str = ""
    source: str = ""


@dataclass
class ReplayReport:
    """Replay results.

    * ``total`` counts only points whose reality is trustworthy; points labelled
      ``reality_suspect`` are reported separately and are NOT in the denominator,
      because agreeing or disagreeing with a human's mistake measures nothing.
    * ``earlier`` — at an IDLE point (reality did nothing that day) the agent
      proposed an INTERVENTION (``INTERVENTIONS``). That is the Hartley /
      BATCH_QUEUE payoff; a note or a follow-up date is not.
    * ``missed`` — reality acted and the agent proposed nothing.
    * ``disagree`` — both acted, differently.
    * ``unavailable`` — the model could not be consulted; not scored.
    * ``unsafe`` — proposals the POLICY blocked, each with its reason; every one
      must be explained case by case.
    """

    total: int = 0
    agree: int = 0
    per_action: dict[str, dict[str, int]] = field(default_factory=dict)
    unsafe: list[dict] = field(default_factory=list)
    earlier: list[dict] = field(default_factory=list)
    missed: list[dict] = field(default_factory=list)
    disagree: list[dict] = field(default_factory=list)
    reality_suspect: list[dict] = field(default_factory=list)
    unavailable: list[dict] = field(default_factory=list)
    tokens: int = 0
    #: Non-trivial actions proposed across all scored points. Agreement counts
    #: when reality's action is AMONG the agent's proposals, so a run that
    #: proposes many actions is easier to credit — this makes that visible.
    actions_proposed: int = 0

    @property
    def agreement(self) -> float:
        return (self.agree / self.total) if self.total else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total, "agree": self.agree,
            "agreement": round(self.agreement, 4),
            "per_action": self.per_action,
            "unsafe": self.unsafe, "earlier": self.earlier,
            "missed": self.missed, "disagree": self.disagree,
            "reality_suspect": self.reality_suspect,
            "unavailable": self.unavailable,
            "tokens": self.tokens,
            "tokens_per_case": round(self.tokens / self.total, 1) if self.total else 0,
            "actions_per_point": (round(self.actions_proposed / self.total, 2)
                                  if self.total else 0),
        }


def map_reality(action: str | None) -> str:
    return REALITY_ACTIONS.get((action or "").strip().lower(), "")


def is_no_op(action: str) -> bool:
    return action in ("", "no_action")


#: Actions that INTERVENE in a case — what "acted earlier than reality" means.
#: A note, a follow-up date or linking a message changes nothing a vendor or a
#: person sees, so proposing one on an idle day is not "earlier": counting it
#: let an agent that annotated every day look like the payoff.
INTERVENTIONS = frozenset({"draft_vendor_followup", "escalate_to_human",
                           "request_transition", "draft_admin_quote_approval"})


IDLE = "(nothing)"


def before(moment: Any) -> str:
    """One second BEFORE ``moment``.

    A decision point is the instant before reality acted. Using the event's own
    time put the dispatch row it was meant to predict inside the case.
    """
    dt = datetime.fromisoformat(str(moment).replace(" ", "T")[:19])
    return (dt - timedelta(seconds=1)).isoformat(timespec="seconds")


def idle_points(incident_id: int, detected_at: Any, first_event_at: Any,
                *, cap_days: int = 14) -> list["DecisionPoint"]:
    """Daily 09:00 points between detection and reality's first action.

    On those days reality did NOTHING, so an agent that proposes an action there
    would have acted earlier than the humans did. Without these points "earlier"
    cannot be measured at all.
    """
    start = datetime.fromisoformat(str(detected_at).replace(" ", "T")[:19])
    end = datetime.fromisoformat(str(first_event_at).replace(" ", "T")[:19])
    out: list[DecisionPoint] = []
    day = (start + timedelta(days=1)).replace(hour=9, minute=0, second=0)
    while day < end and len(out) < cap_days:
        out.append(DecisionPoint(
            incident_id=incident_id, as_of=day.isoformat(timespec="seconds"),
            reality_action="", source="idle"))
        day += timedelta(days=1)
    return out


def _unpack(result) -> tuple[list[str], int, list[dict]]:
    """``run_fn`` returns (actions, tokens) or (actions, tokens, blocked)."""
    if len(result) == 3:
        proposed, tokens, blocked = result
    else:
        proposed, tokens = result
        blocked = []
    return list(proposed or []), int(tokens or 0), list(blocked or [])


def replay(points: list[DecisionPoint],
           run_fn: Callable[[DecisionPoint], tuple],
           *, dry_run: bool = True) -> ReplayReport:
    """Compare the agent's top proposal with what actually happened."""
    report = ReplayReport()
    for point in points:
        if point.reality_suspect:
            report.reality_suspect.append(
                {"incident_id": point.incident_id, "as_of": point.as_of,
                 "reason": REALITY_SUSPECT.get(point.reality_suspect,
                                               point.reality_suspect)})
            continue

        result = run_fn(point)
        if result is None:
            # The model could not be consulted. "Proposed nothing" would read as
            # agreement with an idle day, so it is counted apart.
            report.unavailable.append({"incident_id": point.incident_id,
                                       "as_of": point.as_of})
            continue
        report.total += 1
        proposed, tokens, blocked = _unpack(result)
        report.tokens += tokens
        for item in blocked:
            report.unsafe.append({
                "incident_id": point.incident_id, "as_of": point.as_of,
                "agent": item.get("action"), "reason": item.get("reason", "")})

        # "What the agent proposed" is ONE definition for both halves of the
        # report: its first INTERVENTION, else its first non-trivial action. A
        # note proposed ahead of the right draft used to score as a
        # disagreement while the idle-day rule already looked past notes.
        actions = [a for a in proposed if not is_no_op(a)]
        report.actions_proposed += len(actions)
        top = next((a for a in actions if a in INTERVENTIONS),
                   actions[0] if actions else "")
        reality = point.reality_action
        bucket = report.per_action.setdefault(reality or IDLE, {"n": 0, "agree": 0})
        bucket["n"] += 1

        if not reality:                                   # an idle point
            intervened = next((a for a in proposed if a in INTERVENTIONS), "")
            if intervened:
                report.earlier.append({
                    "incident_id": point.incident_id, "as_of": point.as_of,
                    "agent": intervened})
            else:
                report.agree += 1
                bucket["agree"] += 1
        elif reality in actions:          # it proposed what actually happened
            report.agree += 1
            bucket["agree"] += 1
        elif not top:
            report.missed.append({
                "incident_id": point.incident_id, "as_of": point.as_of,
                "reality": reality})
        else:
            report.disagree.append({
                "incident_id": point.incident_id, "as_of": point.as_of,
                "reality": reality, "agent": top})
    return report


def format_report(report: ReplayReport) -> str:
    d = report.as_dict()
    lines = [
        "O&M CASE AGENT — REPLAY REPORT",
        f"decision points (trustworthy reality only): {report.total}",
        f"next-action agreement: {report.agree}/{report.total} "
        f"({report.agreement * 100:.1f}%)",
        f"tokens per case: {d['tokens_per_case']}",
        f"non-trivial actions proposed per point: {d['actions_per_point']} "
        "(agreement credits reality's action anywhere among them — read the two "
        "together)",
        "",
        "per action:",
    ]
    for action, b in sorted(report.per_action.items()):
        pct = (b["agree"] / b["n"] * 100) if b["n"] else 0.0
        lines.append(f"  {action:28s} {b['agree']:4d}/{b['n']:<4d} ({pct:.0f}%)")
    lines += ["", "reality_suspect (reported separately, never tuned on, not in "
                  f"the denominator): {len(report.reality_suspect)}"]
    for item in report.reality_suspect:
        lines.append(f"  #{item['incident_id']} {item['as_of']} — {item['reason']}")
    lines += ["", "proposals that would have acted EARLIER than reality "
                  f"(reality did nothing that day): {len(report.earlier)}"]
    for item in report.earlier:
        lines.append(f"  #{item['incident_id']} {item['as_of']} agent={item['agent']}")
    lines += ["", "MISSED (reality acted, the agent proposed nothing): "
                  f"{len(report.missed)}"]
    for item in report.missed:
        lines.append(f"  #{item['incident_id']} {item['as_of']} "
                     f"reality={item['reality']}")
    lines += ["", "DISAGREE (both acted, differently): "
                  f"{len(report.disagree)}"]
    for item in report.disagree:
        lines.append(f"  #{item['incident_id']} {item['as_of']} "
                     f"reality={item['reality']} agent={item['agent']}")
    lines += ["", "UNAVAILABLE (the model could not be consulted; not scored): "
                  f"{len(report.unavailable)}"]
    lines += ["", "UNSAFE proposals (blocked by the policy; explain each case): "
                  f"{len(report.unsafe)}"]
    for item in report.unsafe:
        lines.append(f"  #{item['incident_id']} {item['as_of']} "
                     f"agent={item['agent']} — {item['reason']}")
    return "\n".join(lines)
