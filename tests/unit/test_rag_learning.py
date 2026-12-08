"""The learning layer must remember usefully, forget nothing silently, and
never be able to excuse a live failure with a remembered one.

Three properties are pinned here, each guarding a way this kind of layer
normally goes wrong:

1. **Memory informs, it never decides.** Retrieved context reaches the decision
   engine as prompt text; `decision._clamp` still holds over the result. A
   mis-recorded "benign" that could auto-pass a red would be a weakened check
   with a half-life measured in sessions rather than minutes.
2. **`unknown` is not `benign`.** "We never diagnosed this" and "we determined
   this was fine" must stay distinguishable, or the store learns to excuse
   things it never looked at.
3. **Usage data carries no identity and no content.** These rows describe named
   people using a production system, in a repo sanitised for open-source
   release.

No database, no pgvector, no network — the store and usage reader are faked.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core import rag_learning, usage_tracker  # noqa: E402
from tests.autonomous.orchestrator import learning as orch_learning  # noqa: E402
from tests.autonomous.orchestrator.decision import DecisionEngine  # noqa: E402
from tests.autonomous.orchestrator.model import (  # noqa: E402
    Attempt,
    Component,
    Verdict,
)


class FakeStore:
    def __init__(self, available=True, hits=None):
        self.available = available
        self.hits = hits or []
        self.upserts: list[dict] = []

    def is_available(self):
        return self.available

    def upsert(self, doc_type, content, metadata=None, scope_key=None):
        self.upserts.append({"doc_type": doc_type, "content": content,
                             "metadata": metadata or {}, "scope_key": scope_key})
        return len(self.upserts)

    def search(self, query, doc_type, k=3, scope_key=None):
        return [h for h in self.hits if h.get("doc_type") == doc_type][:k]


@pytest.fixture
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(rag_learning, "_store", lambda: fake)
    return fake


def _component(sid="ap-inbox-triage", tab="ap", telemetry=None):
    return Component(scenario_id=sid, tab=tab, telemetry_paths=telemetry or [])


def _attempt(color="red", findings=None, number=1, decision=None):
    att = Attempt(number=number,
                  verdict=Verdict(color=color, summary=f"{color} verdict",
                                  findings=findings or []))
    att.decision = decision
    return att


# ── Scope: operational knowledge is never global ─────────────────────────────

@pytest.mark.parametrize("writer,args", [
    ("record_finding", dict(scenario_id="s", signature="sig", symptom="boom")),
    ("record_precedent", dict(title="t", body="b", source="CLAUDE.md")),
])
def test_learning_documents_are_full_access_never_global(store, writer, args):
    """NULL scope_key means "share with every scoped user".

    Findings carry production paths and error text, so writing them global
    would push tenant data into a scoped user's prompt — the exact defect
    migration 0014 exists to close.
    """
    getattr(rag_learning, writer)(**args)
    assert store.upserts
    assert store.upserts[-1]["scope_key"] == "*"
    assert store.upserts[-1]["scope_key"] is not None


def test_unknown_outcome_is_never_silently_upgraded(store):
    rag_learning.record_finding(scenario_id="s", signature="sig", symptom="x",
                                outcome="totally-fine-honest")
    assert store.upserts[-1]["metadata"]["outcome"] == "unknown"


def test_recorded_outcome_round_trips_when_valid(store):
    rag_learning.record_finding(scenario_id="s", signature="sig", symptom="x",
                                outcome="deliberate_pause")
    assert store.upserts[-1]["metadata"]["outcome"] == "deliberate_pause"


def test_everything_degrades_to_empty_without_a_store(monkeypatch):
    monkeypatch.setattr(rag_learning, "_store", lambda: None)
    assert rag_learning.record_finding("s", "sig", "x") is None
    assert rag_learning.recall_findings("x") == []
    assert rag_learning.recall_precedents("x") == []
    assert rag_learning.record_human_journeys() == 0


def test_context_block_is_empty_when_nothing_is_known(store, monkeypatch):
    """An empty memory must read as empty, never as reassurance."""
    monkeypatch.setattr(rag_learning, "prior_outcome", lambda sig: None)
    assert rag_learning.context_block("some symptom", signature="sig") == ""


def test_context_block_labels_a_precedent_as_not_to_patch(monkeypatch, store):
    store.hits = [{"doc_type": rag_learning.DOC_PRECEDENT, "score": 0.9,
                   "content": "curtailment tracker never bills", "metadata": {}}]
    monkeypatch.setattr(rag_learning, "prior_outcome", lambda sig: None)
    block = rag_learning.context_block("curtailment billing", signature="")
    assert "deliberate pause" in block
    assert "NOT a defect to patch" in block
    # And the whole block is framed as evidence, not authority.
    assert "not clear a current failing verdict" in block.lower() \
        or "NOT authority" in block


# ── The invariant survives retrieval ─────────────────────────────────────────

class _LLM:
    def __init__(self, payload):
        self.payload = payload
        self.last_user = ""

    def generate_json(self, system, user):
        self.last_user = user
        return self.payload


def test_retrieved_benign_memory_cannot_clear_a_live_red():
    """The whole point. Memory is context; the clamp still holds."""
    llm = _LLM({"action": "accept", "severity": "none", "confidence": "high",
                "rationale": "we saw this before and it was benign"})
    d = DecisionEngine(llm=llm).review_attempt(
        _component(), _attempt("red"),
        context="RETRIEVED CONTEXT: identical finding previously resolved as 'benign'.",
    )
    assert d.action == "escalate"
    assert d.converged is False
    assert d.clamped is True


def test_context_actually_reaches_the_model():
    llm = _LLM({"action": "remediate", "severity": "high", "rationale": "r"})
    DecisionEngine(llm=llm).review_attempt(
        _component(), _attempt("red"), context="RETRIEVED CONTEXT: marker-12345")
    assert "marker-12345" in llm.last_user


def test_review_without_context_is_unchanged():
    llm = _LLM({"action": "remediate", "severity": "high", "rationale": "r"})
    DecisionEngine(llm=llm).review_attempt(_component(), _attempt("red"))
    assert "RETRIEVED CONTEXT" not in llm.last_user


# ── Outcome derivation: from what the loop DID ───────────────────────────────

def test_outcome_is_transient_when_a_retry_made_it_pass():
    from tests.autonomous.orchestrator.decision import Decision
    comp = _component()
    comp.attempts = [
        _attempt("red", decision=Decision(action="retry")),
        _attempt("green", number=2, decision=Decision(action="accept")),
    ]
    assert orch_learning._outcome_for(comp, comp.attempts, comp.attempts[0]) == "transient"


def test_outcome_is_fixed_when_it_passed_without_a_retry():
    from tests.autonomous.orchestrator.decision import Decision
    comp = _component()
    comp.attempts = [
        _attempt("red", decision=Decision(action="remediate")),
        _attempt("green", number=2, decision=Decision(action="accept")),
    ]
    assert orch_learning._outcome_for(comp, comp.attempts, comp.attempts[0]) == "fixed"


def test_outcome_is_deliberate_pause_when_a_precedent_matched():
    from tests.autonomous.orchestrator.decision import Decision
    comp = _component()
    comp.attempts = [_attempt("red", decision=Decision(
        action="escalate", known_precedent="CLAUDE.md — curtailment never bills"))]
    assert orch_learning._outcome_for(comp, comp.attempts, comp.attempts[0]) \
        == "deliberate_pause"


def test_outcome_without_a_decision_is_unknown_not_benign():
    comp = _component()
    comp.attempts = [_attempt("red", decision=None)]
    assert orch_learning._outcome_for(comp, comp.attempts, comp.attempts[0]) == "unknown"


def test_record_pass_writes_one_document_per_finding(store):
    from tests.autonomous.orchestrator.decision import Decision
    comp = _component()
    comp.attempts = [_attempt("red", findings=[
        {"type": "server_error", "path": "/api/runs", "status": 500},
        {"type": "console_error", "url": "/api/kpis"},
    ], decision=Decision(action="remediate", severity="high"))]
    assert orch_learning.record_pass([comp], "sess-1") == 2
    assert all(u["metadata"]["outcome"] == "real_defect" for u in store.upserts)
    assert all(u["metadata"]["session_id"] == "sess-1" for u in store.upserts)


def test_record_pass_writes_nothing_for_a_clean_component(store):
    comp = _component()
    comp.attempts = [_attempt("green")]
    assert orch_learning.record_pass([comp], "sess-1") == 0
    assert store.upserts == []


# ── Prioritisation by real human traffic ─────────────────────────────────────

def test_prioritise_orders_by_observed_traffic(monkeypatch):
    monkeypatch.setattr(orch_learning, "tab_weights",
                        lambda days=30: {"finance": 500, "ap": 90, "storage": 5})
    comps = [_component("a", "storage"), _component("b", "ap"),
             _component("c", "finance"), _component("d", "unmapped")]
    out = orch_learning.prioritise(comps)
    assert [c.scenario_id for c in out] == ["c", "b", "a", "d"]


def test_prioritise_preserves_order_when_usage_is_unknown(monkeypatch):
    """An unknown weight must not silently reshuffle the corpus — a stable
    order is what makes two passes comparable."""
    monkeypatch.setattr(orch_learning, "tab_weights", lambda days=30: {})
    comps = [_component("a", "storage"), _component("b", "ap")]
    assert [c.scenario_id for c in orch_learning.prioritise(comps)] == ["a", "b"]
    # And the input list is not mutated.
    assert [c.scenario_id for c in comps] == ["a", "b"]


def test_prioritise_is_stable_within_a_tab(monkeypatch):
    monkeypatch.setattr(orch_learning, "tab_weights", lambda days=30: {"ap": 10})
    comps = [_component(s, "ap") for s in ("a", "b", "c")]
    assert [c.scenario_id for c in orch_learning.prioritise(comps)] == ["a", "b", "c"]


def test_coverage_gaps_names_endpoints_no_scenario_covers(monkeypatch):
    monkeypatch.setattr(orch_learning, "USAGE_WINDOW_DAYS", 30)
    import core.usage_tracker as ut
    monkeypatch.setattr(ut, "error_paths", lambda days=30, limit=25: [
        {"path": "/api/finance/covenants", "tab": "finance", "status": 500,
         "hits": 12, "users": 3}])
    monkeypatch.setattr(ut, "top_paths", lambda days=30, limit=60: [
        {"path": "/api/runs", "tab": "admin", "hits": 900, "users": 4},
        {"path": "/api/om/pm-schedule", "tab": "om-console", "hits": 40, "users": 2}])

    comps = [_component("covered", "admin", telemetry=[{"path": "/api/runs"}])]
    gaps = orch_learning.coverage_gaps(comps)
    paths = [g["path"] for g in gaps]

    assert "/api/runs" not in paths                     # a scenario covers it
    assert "/api/finance/covenants" in paths            # nothing does
    assert "/api/om/pm-schedule" in paths
    # Errors first — a 500 a real person met outranks a merely-popular endpoint.
    assert gaps[0]["kind"] == "error"


# ── Usage capture: no identity, no content ───────────────────────────────────

def test_actor_hash_is_salted_and_never_the_identity():
    h = usage_tracker.actor_hash("someone@example.com")
    assert h and "someone" not in h and "@" not in h
    assert h == usage_tracker.actor_hash("someone@example.com")   # stable
    assert h != usage_tracker.actor_hash("other@example.com")
    assert usage_tracker.actor_hash(None) == ""


@pytest.mark.parametrize("raw,expected", [
    ("/run/943", "/run/<id>"),
    ("/api/ap/invoice/8f3c9a2b1d4e5f60", "/api/ap/invoice/<id>"),
    ("/api/runs?limit=1&project_co=SomeLLC", "/api/runs"),
    ("/api/finance/dscr", "/api/finance/dscr"),
])
def test_paths_are_normalised_and_carry_no_data(raw, expected):
    """Ids and query strings are data. `?project_co=<LLC>` is tenant data and
    must never reach a table this repo may open-source."""
    assert usage_tracker.normalise_path(raw) == expected


def test_noise_paths_are_not_recorded():
    for p in ("/health", "/static/app.js", "/favicon.ico", "/login"):
        assert usage_tracker.should_record(p) is False
    assert usage_tracker.should_record("/api/runs") is True


@pytest.mark.parametrize("path,tab", [
    ("/api/ap/inbox-triage", "ap"),
    ("/api/finance/dscr", "finance"),
    ("/api/storage/scenarios", "storage"),
    ("/run/943", "admin"),
    ("/api/nothing-mapped", ""),
])
def test_tab_inference(path, tab):
    assert usage_tracker.tab_for_path(path) == tab


def test_record_never_raises_when_the_database_is_gone(monkeypatch):
    """This runs in after_request on every response. It may never fail one."""
    import db.connection as dbc
    monkeypatch.setattr(dbc, "get_connection",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db")))
    assert usage_tracker.record("GET", "/api/runs", 200, 12) is False
    assert usage_tracker.top_paths() == []
    assert usage_tracker.tab_traffic() == []
    assert usage_tracker.error_paths() == []


def test_record_pass_writes_each_signature_once_per_session(store):
    """record_pass runs after EVERY pass. A finding that survives to pass 3
    must not be written three times — the store would bloat without bound and
    semantic recall would be dominated by whichever defect persisted longest."""
    from tests.autonomous.orchestrator.decision import Decision
    orch_learning.forget_session("sess-dup")

    def _failing():
        comp = _component()
        comp.attempts = [_attempt("red", findings=[
            {"type": "server_error", "path": "/api/runs", "status": 500}],
            decision=Decision(action="remediate", severity="high"))]
        return comp

    assert orch_learning.record_pass([_failing()], "sess-dup") == 1
    assert orch_learning.record_pass([_failing()], "sess-dup") == 0   # pass 2
    assert orch_learning.record_pass([_failing()], "sess-dup") == 0   # pass 3
    assert len(store.upserts) == 1

    # A NEW session records the fresh outcome — that is what makes the loop
    # improve rather than freeze on its first verdict.
    assert orch_learning.record_pass([_failing()], "sess-next") == 1
    orch_learning.forget_session("sess-dup")
    orch_learning.forget_session("sess-next")
