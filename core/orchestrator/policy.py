"""The orchestrator's policy gate — plain Python, no LLM, no writes.

Every proposed action (from a recipe or from the model) passes through
:func:`evaluate` before it is recorded, and AGAIN at approval time, because the
world may have moved in between (the nightly pipeline may have opened the
ticket the proposal wanted to open).

Rules, in order:

1. the action is in the closed vocabulary and its arguments validate;
2. the caller holds a role the action allows;
3. the target was OBSERVED in this turn's lookups — a model cannot act on an
   inverter or ticket it was never shown (the case agent's evidence rule);
4. the target is inside the caller's portfolio scope;
5. the action is legal against CURRENT state, read now:
   * ``create_ticket``: no open ticket already exists for that inverter;
   * ``dispatch_incidents``: every ticket is MONITORING or BATCH_QUEUE, the
     only statuses ``3-dispatch.py --dispatch-incident`` will promote;
   * ``run_case_agent``: the ticket is open and the case agent is enabled;
   * ``run_agent``: the agent is runnable and every flag is one its Run
     dialog defines;
6. an identical proposal is not already awaiting a decision;
7. the mode is clamped (``shadow`` | ``propose``; never ``auto``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.portfolio import scope_allows

from .actions import ACTIONS, ActionError, ProposedAction, args_hash, clamp_mode, validate_args

DISPATCHABLE = ("MONITORING", "BATCH_QUEUE")


@dataclass
class Decision:
    allowed: bool
    mode: str
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    blocked_reason: str = ""
    args_hash: str = ""
    label: str = ""
    rationale: str = ""

    def as_dict(self) -> dict:
        return {"allowed": self.allowed, "mode": self.mode, "action": self.action,
                "args": self.args, "blocked_reason": self.blocked_reason,
                "args_hash": self.args_hash, "label": self.label,
                "rationale": self.rationale}


@dataclass
class PolicyContext:
    roles: set[str]
    om_conn: Any = None
    scope_llcs: set | None = None          # None = full access
    # Scope for an ACTION, by the roles that may take it: roles -> llc set or
    # None (full). A caller who is field_ops on one portfolio and admin on
    # another holds both roles somewhere, but may only take an admin action
    # where they are admin. None here = use scope_llcs for every action.
    action_scope: Any = None
    observed_inverters: set[int] = field(default_factory=set)
    observed_incidents: set[int] = field(default_factory=set)
    runnable_agents: dict[str, set[str]] = field(default_factory=dict)  # key -> flag names
    case_agent_enabled: bool = True
    pending: set[tuple[str, str]] = field(default_factory=set)
    modes: dict[str, str] = field(default_factory=dict)
    default_mode: str = "propose"


def _block(p: ProposedAction, args: dict, reason: str) -> Decision:
    return Decision(False, "shadow", p.action, args, reason,
                    args_hash(p.action, args or p.args or {}), p.label, p.rationale)


def _scope_for(ctx: PolicyContext, action: str):
    """The llc set the caller may take *action* in; None = everywhere."""
    if ctx.action_scope is None:
        return ctx.scope_llcs
    return ctx.action_scope(tuple(ACTIONS[action].roles))


def _site_scope_ok(ctx: PolicyContext, site_id, action: str) -> bool:
    scope = _scope_for(ctx, action)
    if scope is None:
        return True
    row = ctx.om_conn.execute("SELECT project_co FROM site_registry WHERE site_id = ?",
                              (site_id,)).fetchone()
    # a ticket with no site is the home portfolio's (scope_allows)
    return scope_allows(scope, row["project_co"] if row else None)


def targets_in_scope(action: str, args: dict, ctx: PolicyContext) -> bool:
    """Is every site this stored action targets inside the caller's scope for
    it? The whole of what a REJECT is checked against (state legality does not
    matter when declining). A tenant-wide action is in scope only for a
    full-scope caller; an action whose target cannot be read is not in scope."""
    if action not in ACTIONS:
        return False
    if _scope_for(ctx, action) is None:
        return True
    try:
        if action == "create_ticket":
            row = ctx.om_conn.execute(
                "SELECT site_id FROM inverter_registry WHERE inverter_id = ?",
                (int(args["inverter_id"]),)).fetchone()
            return bool(row) and _site_scope_ok(ctx, row["site_id"], action)
        if action in ("dispatch_incidents", "run_case_agent"):
            ids = (args["incident_ids"] if action == "dispatch_incidents"
                   else [args["incident_id"]])
            for iid in ids:
                row = ctx.om_conn.execute(
                    "SELECT site_id FROM incident_tracker WHERE incident_id = ?",
                    (int(iid),)).fetchone()
                if not row or not _site_scope_ok(ctx, row["site_id"], action):
                    return False
            return bool(ids)
    except (KeyError, TypeError, ValueError):
        return False
    return False        # run_agent and anything new: tenant-wide


def evaluate(p: ProposedAction, ctx: PolicyContext) -> Decision:
    try:
        args = validate_args(p.action, p.args)
    except ActionError as exc:
        return _block(p, {}, str(exc))
    spec = ACTIONS[p.action]

    if "admin" not in ctx.roles and not (set(spec.roles) & ctx.roles):
        return _block(p, args, f"{p.action} needs one of the roles {list(spec.roles)}")

    if p.action == "create_ticket":
        inv_id = args["inverter_id"]
        if inv_id not in ctx.observed_inverters:
            return _block(p, args, f"inverter {inv_id} was not among the flagged "
                                   "inverters this request looked at")
        inv = ctx.om_conn.execute(
            "SELECT inverter_id, site_id, ae_site_name, ae_inverter_name "
            "FROM inverter_registry WHERE inverter_id = ?", (inv_id,)).fetchone()
        if inv is None:
            return _block(p, args, f"inverter {inv_id} does not exist")
        if not _site_scope_ok(ctx, inv["site_id"], p.action):
            return _block(p, args, "that inverter's site is outside your portfolio scope")
        open_t = ctx.om_conn.execute(
            "SELECT incident_id, status FROM incident_tracker "
            "WHERE status <> 'CLOSED' AND (inverter_id = ? OR "
            "      (ae_site_name = ? AND ae_inverter_name = ?)) "
            "ORDER BY incident_id LIMIT 1",
            (inv_id, inv["ae_site_name"], inv["ae_inverter_name"])).fetchone()
        if open_t is not None:
            return _block(p, args, f"ticket #{open_t['incident_id']} is already open for "
                                   f"this inverter ({open_t['status']})")

    elif p.action in ("dispatch_incidents", "run_case_agent"):
        ids = args["incident_ids"] if p.action == "dispatch_incidents" else [args["incident_id"]]
        for iid in ids:
            if iid not in ctx.observed_incidents:
                return _block(p, args, f"ticket #{iid} was not among the tickets this "
                                       "request looked at")
            row = ctx.om_conn.execute(
                "SELECT incident_id, status, site_id FROM incident_tracker "
                "WHERE incident_id = ?", (iid,)).fetchone()
            if row is None:
                return _block(p, args, f"ticket #{iid} does not exist")
            if not _site_scope_ok(ctx, row["site_id"], p.action):
                return _block(p, args, f"ticket #{iid} is outside your portfolio scope")
            if p.action == "dispatch_incidents" and row["status"] not in DISPATCHABLE:
                return _block(p, args, f"ticket #{iid} is {row['status']}; only "
                                       f"{'/'.join(DISPATCHABLE)} tickets can be dispatched "
                                       "(follow up on a dispatched ticket with the case agent)")
            if p.action == "run_case_agent":
                if row["status"] == "CLOSED":
                    return _block(p, args, f"ticket #{iid} is closed")
                if not ctx.case_agent_enabled:
                    return _block(p, args, "the O&M case agent is disabled (om-agent.json)")

    elif p.action == "run_agent":
        # An agent run covers every portfolio in the deployment, so it is not
        # an action a portfolio-scoped caller can take.
        if _scope_for(ctx, p.action) is not None:
            return _block(p, args, "running an agent covers every portfolio and needs "
                                   "a platform-wide admin")
        flags_ok = ctx.runnable_agents.get(args["agent"])
        if flags_ok is None:
            return _block(p, args, f"{args['agent']!r} is not an agent the dashboard can run")
        extra = set(args["flags"]) - flags_ok
        if extra:
            return _block(p, args, f"{args['agent']} has no Run-dialog flag(s) {sorted(extra)}")

    digest = args_hash(p.action, args)
    if (p.action, digest) in ctx.pending:
        return _block(p, args, "an identical proposal is already waiting for a decision")

    mode = clamp_mode(ctx.modes.get(p.action) or ctx.default_mode)
    return Decision(True, mode, p.action, args, "", digest, p.label, p.rationale)
