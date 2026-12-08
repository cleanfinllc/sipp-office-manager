"""An unsent draft is a stalled case, and the case says how long it has stalled.

Production ticket 409 (2026-11-12): its visit add-on draft had sat unsent
since 11-03 and its PM was two days overdue, and the agent proposed
``no_action``. Two things misled it:

* the case labelled ``dispatch_email_sent_at`` "days since dispatch email",
  but 3-dispatch stamps that column when it CREATES the draft — so the model
  was told a vendor had been waiting on mail nobody had sent;
* rule 1 said only that an unsent draft "is not no response", which reads as
  "do nothing".

The case now says "days since dispatch draft created" and, when the thread
lookup established the draft is unsent, "dispatch draft UNSENT for N day(s)";
the prompt (config/prompts/om_case_agent.md) turns that into
``escalate_to_human`` at 2+ days, and makes overdue work never ``no_action``.
"""
from __future__ import annotations

from core.om_case.case_file import CaseFile, CaseRecord, render

NOW = "2026-11-12T15:00:00"
DRAFT_ID = "r-1100000000000000002"


def _case(**over) -> CaseFile:
    case = CaseFile(incident_id=409, now=NOW, ticket={
        "incident_id": 409, "status": "DISPATCHED",
        "detected_at": "2026-10-28T07:00:00",
        "dispatch_email_sent_at": "2026-11-01T07:10:00",
        "gmail_thread_id": DRAFT_ID,
    })
    case.dispatch = [
        CaseRecord({"log_id": 1, "action": "dispatch_draft", "gmail_draft_id": "r123",
                    "sent_at": "2026-11-01T07:10:00"}, "dispatch_log:1"),
        CaseRecord({"log_id": 2, "action": "visit_addon_draft", "gmail_draft_id": DRAFT_ID,
                    "sent_at": "2026-11-03T07:10:00"}, "dispatch_log:2"),
        CaseRecord({"log_id": 3, "action": "review_flag", "gmail_draft_id": None,
                    "sent_at": "2026-11-05T07:10:00"}, "dispatch_log:3"),
    ]
    case.thread_status = "draft_unsent"
    for key, value in over.items():
        setattr(case, key, value)
    return case


def _computed_line(text: str) -> str:
    return next(line for line in text.splitlines() if line.startswith("(computed) days since"))


def test_the_dispatch_age_is_labelled_as_draft_creation():
    line = _computed_line(render(_case()))
    assert "days since dispatch draft created=11" in line
    assert "days since dispatch email" not in line


def test_the_unsent_draft_age_runs_from_the_draft_the_ticket_points_at():
    """The ticket's stored thread id is the add-on draft created 11-03 — nine
    days, not the eleven since the first draft or the seven since the newest
    dispatch_log row (a review flag, which is not a draft)."""
    assert "dispatch draft UNSENT for 9 day(s)" in _computed_line(render(_case()))


def test_without_a_matching_row_the_latest_draft_row_is_used():
    case = _case(ticket={**_case().ticket, "gmail_thread_id": "r999"})
    assert "dispatch draft UNSENT for 9 day(s)" in _computed_line(render(case))


def test_with_no_draft_rows_the_ticket_stamp_is_used():
    assert "dispatch draft UNSENT for 11 day(s)" in _computed_line(render(_case(dispatch=[])))


def test_no_unsent_age_unless_the_draft_is_known_unsent():
    for status in ("ok", "unreachable", "no_thread", "not_requested"):
        assert "UNSENT" not in render(_case(thread_status=status)), status


def test_the_prompt_acts_on_the_exact_phrase_the_case_prints():
    """Rule 1 keys on the case's wording; if either side drifts the rule
    silently stops firing."""
    from core.om_agent.prompt import SYSTEM_PROMPT
    assert 'dispatch draft UNSENT for N day(s)' in SYSTEM_PROMPT
    rule1 = SYSTEM_PROMPT.split("\n1. ", 1)[1].split("\n2. ", 1)[0]
    assert "escalate_to_human" in rule1 and "STALLED" in rule1
    assert "never chase a vendor" in rule1


def test_overdue_work_is_never_no_action():
    from core.om_agent.prompt import SYSTEM_PROMPT
    rule10 = SYSTEM_PROMPT.split("\n10. ", 1)[1]
    assert "never no_action" in rule10 and "escalate_to_human" in rule10
    assert "OVERDUE" in rule10   # the word the PM render prints


# ── The case agent's turn prompts are tracked config too ─────────────────────

def test_the_decide_prompt_sent_is_a_rendered_prompt_and_is_what_is_hashed():
    """The graph appended the tool list (and, for the investigate turn, two
    more lines) in Python, which dropped the prompt id from every llm_usage
    line and left agent_runs.prompt_hash covering only part of what was sent."""
    import json

    from core.om_agent import graph
    from core.om_agent.prompt import SYSTEM_PROMPT, prompt_hash
    sent = graph._system(SYSTEM_PROMPT)
    assert sent.prompt_id == "om_case_agent_decide"
    assert sent.startswith(str(SYSTEM_PROMPT))
    assert sent.endswith(json.dumps(graph.TOOL_SCHEMA, sort_keys=True))
    assert prompt_hash(sent) != prompt_hash(SYSTEM_PROMPT)


def test_the_investigate_turn_sends_rendered_prompts_for_the_run_prompt():
    from core.om_agent import graph

    seen = []

    def llm(**kw):
        seen.append(kw)
        return {"tools": []}

    graph.investigate(None, base_text="CASE", llm=llm, max_steps=1,
                      system_prompt="BASE RULES")
    (call,) = seen
    assert call["system"].prompt_id == "om_case_agent_investigate"
    assert call["system"] == "BASE RULES\nAsk for read-only tools only."
    assert call["user"].prompt_id == "om_case_agent_investigate_user"
    assert call["user"].startswith("CASE\n\n")
