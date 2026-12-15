"""The orchestrator's policy gate and action vocabulary — every rule, in order.

The gate is the only thing between a model's proposal and an Approve button,
so each rule is pinned with the state that should trip it.
"""
from __future__ import annotations

import pytest

from core.orchestrator.actions import (ACTIONS, ActionError, ProposedAction, args_hash,
                                       clamp_mode, validate_args)
from core.orchestrator.policy import PolicyContext, evaluate
from tests.support.fake_db import FakeConn


def _om(*, open_for_inverter=None, ticket_status="MONITORING", site_llc="Pine Hollow Solar LLC"):
    return (FakeConn()
            .route("FROM inverter_registry WHERE inverter_id", lambda p: [] if p[0] == 999 else [
                {"inverter_id": p[0], "site_id": 3, "ae_site_name": "Pine Hollow",
                 "ae_inverter_name": f"Inverter {p[0]}"}])
            .route("FROM incident_tracker WHERE status <> 'CLOSED'",
                   [{"incident_id": open_for_inverter, "status": "DISPATCHED"}]
                   if open_for_inverter else [])
            .route("FROM incident_tracker WHERE incident_id", lambda p: [] if p[0] == 999 else [
                {"incident_id": p[0], "status": ticket_status, "site_id": 3}])
            .route("FROM site_registry", [{"project_co": site_llc}]))


def _ctx(**kw):
    base = dict(roles={"field_ops"}, om_conn=_om(), observed_inverters={11, 999},
                observed_incidents={153, 325, 999}, runnable_agents={"ar_checker": {"months"}})
    base.update(kw)
    return PolicyContext(**base)


# ── vocabulary ────────────────────────────────────────────────────────────

def test_unknown_action_is_blocked():
    d = evaluate(ProposedAction("send_email", {"to": "vendor"}), _ctx())
    assert not d.allowed and "unknown action" in d.blocked_reason


def test_unknown_argument_is_refused():
    with pytest.raises(ActionError, match="unexpected"):
        validate_args("run_case_agent", {"incident_id": 1, "draft_body": "hi"})


@pytest.mark.parametrize("bad", [True, 0, -3, "12a", 1.5, "1.0"])
def test_ids_must_be_positive_integers(bad):
    with pytest.raises(ActionError):
        validate_args("run_case_agent", {"incident_id": bad})


def test_dispatch_is_capped_and_deduplicated():
    assert validate_args("dispatch_incidents", {"incident_ids": [3, "3", 2]})["incident_ids"] == [2, 3]
    with pytest.raises(ActionError, match="at most 25"):
        validate_args("dispatch_incidents", {"incident_ids": list(range(1, 27))})


@pytest.mark.parametrize("configured,mode", [
    ("auto", "propose"), ("AUTO", "propose"), ("propose", "propose"),
    ("shadow", "shadow"), ("execute", "shadow"), (None, "propose"),
])
def test_mode_never_exceeds_propose(configured, mode):
    assert clamp_mode(configured) == mode


def test_args_hash_is_order_independent():
    assert args_hash("x", {"a": 1, "b": [2]}) == args_hash("x", {"b": [2], "a": 1})


# ── roles ─────────────────────────────────────────────────────────────────

def test_role_without_the_action_is_blocked():
    d = evaluate(ProposedAction("run_case_agent", {"incident_id": 153}), _ctx(roles={"finance"}))
    assert not d.allowed and "roles" in d.blocked_reason


def test_run_agent_is_admin_only():
    d = evaluate(ProposedAction("run_agent", {"agent": "ar_checker"}), _ctx())
    assert not d.allowed
    assert evaluate(ProposedAction("run_agent", {"agent": "ar_checker"}),
                    _ctx(roles={"admin"})).allowed


# ── observed-this-turn ────────────────────────────────────────────────────

def test_create_ticket_requires_an_observed_inverter():
    d = evaluate(ProposedAction("create_ticket", {"inverter_id": 12, "reason": "r"}), _ctx())
    assert not d.allowed and "not among the flagged" in d.blocked_reason


def test_ticket_actions_require_an_observed_ticket():
    d = evaluate(ProposedAction("run_case_agent", {"incident_id": 4242}), _ctx())
    assert not d.allowed and "not among the tickets" in d.blocked_reason


# ── existence, scope and current state ───────────────────────────────────

def test_missing_inverter_and_ticket_are_blocked():
    assert "does not exist" in evaluate(
        ProposedAction("create_ticket", {"inverter_id": 999, "reason": "r"}), _ctx()).blocked_reason
    assert "does not exist" in evaluate(
        ProposedAction("run_case_agent", {"incident_id": 999}), _ctx()).blocked_reason


def test_scope_blocks_another_portfolio():
    ctx = _ctx(scope_llcs={"Fairhaven Solar LLC"})
    assert "scope" in evaluate(ProposedAction("create_ticket", {"inverter_id": 11, "reason": "r"}),
                               ctx).blocked_reason
    assert "scope" in evaluate(ProposedAction("run_case_agent", {"incident_id": 153}),
                               ctx).blocked_reason
    assert evaluate(ProposedAction("run_case_agent", {"incident_id": 153}),
                    _ctx(scope_llcs={"Pine Hollow Solar LLC"})).allowed


def test_create_ticket_refused_when_one_is_already_open():
    d = evaluate(ProposedAction("create_ticket", {"inverter_id": 11, "reason": "r"}),
                 _ctx(om_conn=_om(open_for_inverter=325)))
    assert not d.allowed and "#325 is already open" in d.blocked_reason


def test_create_ticket_allowed_when_none_is_open():
    d = evaluate(ProposedAction("create_ticket", {"inverter_id": 11, "reason": "r",
                                                  "then_dispatch": True}), _ctx())
    assert d.allowed and d.mode == "propose" and d.args["then_dispatch"] is True


@pytest.mark.parametrize("status,ok", [("MONITORING", True), ("BATCH_QUEUE", True),
                                       ("DISPATCHED", False), ("CLOSED", False)])
def test_dispatch_only_promotable_statuses(status, ok):
    d = evaluate(ProposedAction("dispatch_incidents", {"incident_ids": [153]}),
                 _ctx(om_conn=_om(ticket_status=status)))
    assert d.allowed is ok
    if not ok:
        assert "case agent" in d.blocked_reason


def test_case_agent_refuses_closed_ticket_and_disabled_agent():
    assert "closed" in evaluate(ProposedAction("run_case_agent", {"incident_id": 153}),
                                _ctx(om_conn=_om(ticket_status="CLOSED"))).blocked_reason
    assert "disabled" in evaluate(ProposedAction("run_case_agent", {"incident_id": 153}),
                                  _ctx(case_agent_enabled=False)).blocked_reason


def test_run_agent_flags_must_be_run_dialog_flags():
    ctx = _ctx(roles={"admin"})
    assert evaluate(ProposedAction("run_agent", {"agent": "ar_checker", "flags": {"months": 3}}),
                    ctx).allowed
    d = evaluate(ProposedAction("run_agent", {"agent": "ar_checker", "flags": {"delete_all": 1}}),
                 ctx)
    assert not d.allowed and "delete_all" in d.blocked_reason
    assert "not an agent" in evaluate(ProposedAction("run_agent", {"agent": "rm_rf"}),
                                      ctx).blocked_reason


# ── duplicates and mode ──────────────────────────────────────────────────

def test_identical_pending_proposal_is_blocked():
    args = validate_args("run_case_agent", {"incident_id": 153})
    ctx = _ctx(pending={("run_case_agent", args_hash("run_case_agent", args))})
    d = evaluate(ProposedAction("run_case_agent", {"incident_id": 153}), ctx)
    assert not d.allowed and "already waiting" in d.blocked_reason


def test_configured_auto_still_proposes_and_shadow_is_honoured():
    p = ProposedAction("run_case_agent", {"incident_id": 153})
    assert evaluate(p, _ctx(modes={"run_case_agent": "auto"})).mode == "propose"
    assert evaluate(p, _ctx(modes={"run_case_agent": "shadow"})).mode == "shadow"


def test_every_action_has_a_policy_branch_and_an_executor():
    """A new action needs a state rule here and a writer in executor.py."""
    import inspect

    from core.orchestrator import executor, policy
    src_policy = inspect.getsource(policy.evaluate)
    src_exec = inspect.getsource(executor._execute)
    for name in ACTIONS:
        assert f'"{name}"' in src_policy, f"policy has no rule for {name}"
        assert f'"{name}"' in src_exec, f"executor has no writer for {name}"
