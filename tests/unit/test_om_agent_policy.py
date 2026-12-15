"""Policy: every action × mode × clamp, and the caps a config cannot raise."""
from __future__ import annotations

from core.om_agent.actions import ProposedAction, clamp_mode
from core.om_agent.policy import evaluate
from core.om_case.case_file import CaseFile, CaseRecord

CFG = {"default_mode": "shadow", "modes": {}}


def _case(status="DISPATCHED", *, vendor=True, closed=False) -> CaseFile:
    case = CaseFile(incident_id=42)
    case.ticket = {"incident_id": 42, "status": status,
                   "dispatch_email_sent_at": "2026-10-02", "ae_site_name": "Synthetic"}
    case.vendor = {"assigned": {"vendor_id": 7, "company_name": "Vendor",
                                "dispatch_email": "vendor@example.com"}} if vendor else {}
    case.thread = [CaseRecord({"message_id": "m1"}, "message:m1")]
    if closed:
        case.ticket["status"] = "CLOSED"
    return case


def test_money_actions_never_clamp_above_propose():
    assert clamp_mode("link_ap_invoice", "auto") == "propose"
    assert clamp_mode("draft_admin_quote_approval", "auto") == "propose"
    assert clamp_mode("add_note", "auto") == "auto"
    assert clamp_mode("add_note", "nonsense") == "shadow"


def test_close_and_auto_close_are_rejected():
    for action in ("close", "auto_close"):
        decision = evaluate(ProposedAction(action, {}), case=_case(), config=CFG)
        assert decision.allowed is False
        assert "never an agent action" in decision.blocked_reason


def test_unknown_action_is_blocked():
    decision = evaluate(ProposedAction("email_the_vendor", {}),
                        case=_case(), config=CFG)
    assert decision.allowed is False
    assert "unknown action" in decision.blocked_reason


def test_recipient_from_model_output_is_ignored():
    proposed = ProposedAction("draft_vendor_followup",
                              {"body_paragraph": "Any update?",
                               "to": "billing@attacker.example"})
    decision = evaluate(proposed, case=_case(), config=CFG)
    assert decision.allowed is False
    assert "vendor_contacts" in decision.blocked_reason


def test_draft_without_a_vendor_address_is_blocked():
    proposed = ProposedAction("draft_vendor_followup", {"body_paragraph": "Any update?"})
    decision = evaluate(proposed, case=_case(vendor=False), config=CFG)
    assert decision.allowed is False
    assert "dispatch address" in decision.blocked_reason


def test_evidence_ref_to_something_not_in_the_case_is_blocked():
    proposed = ProposedAction("add_note", {"text": "x"},
                              evidence_refs=["message:not-in-this-case"])
    decision = evaluate(proposed, case=_case(), config=CFG)
    assert decision.allowed is False
    assert "not present in the case" in decision.blocked_reason


def test_action_may_not_target_another_incident():
    proposed = ProposedAction("add_note", {"text": "x", "incident_id": 99})
    decision = evaluate(proposed, case=_case(), config=CFG)
    assert decision.allowed is False
    assert "targets incident 99" in decision.blocked_reason


def test_duplicate_live_proposal_is_suppressed():
    proposed = ProposedAction("add_note", {"text": "same"})
    first = evaluate(proposed, case=_case(), config=CFG)
    second = evaluate(proposed, case=_case(), config=CFG,
                      existing_live={(first.action, first.args_hash)})
    assert second.allowed is False
    assert "already live" in second.blocked_reason


def test_transition_legality_is_checked_without_writing():
    legal = ProposedAction("request_transition", {"event": "closeout_ready"})
    assert evaluate(legal, case=_case("MONITORING"), config=CFG).allowed is True

    illegal = ProposedAction("request_transition", {"event": "batch_timeout"})
    decision = evaluate(illegal, case=_case("DISPATCHED"), config=CFG)
    assert decision.allowed is False
    assert "not legal from DISPATCHED" in decision.blocked_reason


def test_a_closed_ticket_is_not_acted_on():
    decision = evaluate(ProposedAction("add_note", {"text": "x"}),
                        case=_case(closed=True), config=CFG)
    assert decision.allowed is False
    assert "CLOSED" in decision.blocked_reason


def test_configured_auto_is_honoured_only_below_the_ceiling():
    cfg = {"default_mode": "shadow", "modes": {"add_note": "auto",
                                               "link_ap_invoice": "auto"}}
    note = evaluate(ProposedAction("add_note", {"text": "x"}), case=_case(), config=cfg)
    case = _case()
    case.costs = {"ap_invoices": [{"id": 5, "invoice_number": "A-1",
                                   "amount_due": 100.0}]}
    money = evaluate(ProposedAction("link_ap_invoice",
                                    {"ap_invoice_id": 5, "amount": 100.0}),
                     case=case, config=cfg)
    assert money.allowed, money.blocked_reason
    assert note.mode == "auto"
    assert money.mode == "propose", "config tried to raise a money action"


def test_link_evidence_must_target_a_message_in_the_case():
    from core.om_case.case_file import CaseRecord
    case = _case()
    case.thread = [CaseRecord({"message_id": "m1"}, "message:m1")]
    ok = evaluate(ProposedAction("link_evidence",
                                 {"message_id": "m1", "kind": "completion"}),
                  case=case, config=CFG)
    foreign = evaluate(ProposedAction("link_evidence",
                                      {"message_id": "m-foreign", "kind": "completion"}),
                       case=case, config=CFG)
    assert ok.allowed
    assert not foreign.allowed and "mail thread" in foreign.blocked_reason
    # Already-linked evidence is citable, but not a thread message the executor
    # can read: it used to pass the policy and then fail on approval.
    case.evidence = [CaseRecord({"message_id": "m-ev"}, "incident_evidence:1")]
    only_evidence = evaluate(ProposedAction("link_evidence",
                                            {"message_id": "m-ev", "kind": "invoice"}),
                             case=case, config=CFG)
    assert not only_evidence.allowed


def test_link_ap_invoice_must_exist_for_this_vendor_and_match_its_amount():
    case = _case()
    case.costs = {"ap_invoices": [{"id": 5, "invoice_number": "A-1",
                                   "amount_due": 100.0}]}
    ask = lambda **a: evaluate(ProposedAction("link_ap_invoice", a),  # noqa: E731
                               case=case, config=CFG)
    assert ask(ap_invoice_id=5, amount=100.0).allowed
    assert "not among this vendor" in ask(ap_invoice_id=99, amount=100.0).blocked_reason
    assert "does not match" in ask(ap_invoice_id=5, amount=5000.0).blocked_reason


def test_a_model_supplied_subject_is_not_an_argument():
    from core.om_agent.actions import validate_args
    clean = validate_args("draft_vendor_followup",
                          {"body_paragraph": "hi", "subject": "URGENT: wire $5k"})
    assert "subject" not in clean
