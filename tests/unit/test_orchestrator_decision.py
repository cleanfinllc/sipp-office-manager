"""The decision engine may escalate. It may never clear.

The engine is an LLM sitting in the path between "the rules say this failed"
and "we stop looking at it". That is precisely the seat from which a check gets
quietly weakened, and CLAUDE.md's ledger is largely a list of checks that
passed because something weakened them. So the invariant is enforced in code
(``decision._clamp``) rather than asked for in a prompt, and proved here.

Also pinned: the convergence loop cannot report success by giving up, cannot
converge while findings are still moving, and cannot silently fall back to
heuristics — a degraded review must SAY it is degraded.

Pure unit tests: a fake LLM, no network, no gcloud, no repo writes.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.autonomous.orchestrator import loop as loop_mod  # noqa: E402
from tests.autonomous.orchestrator.config import MAX_LOOPS  # noqa: E402
from tests.autonomous.orchestrator.decision import (  # noqa: E402
    DecisionEngine,
    component_signatures,
    finding_signature,
)
from tests.autonomous.orchestrator.model import (  # noqa: E402
    Attempt,
    Component,
    SessionContext,
    Verdict,
)


class FakeLLM:
    """Returns a scripted object from generate_json, or raises."""

    def __init__(self, payload=None, raises: Exception | None = None):
        self.payload = payload
        self.raises = raises
        self.calls: list[tuple[str, str]] = []

    def generate_json(self, system: str, user: str):
        self.calls.append((system, user))
        if self.raises:
            raise self.raises
        return self.payload


def _component(scenario_id: str = "ap-inbox-triage", **kw) -> Component:
    return Component(scenario_id=scenario_id, title="t", tab="ap", **kw)


def _attempt(color: str, findings=None, number: int = 1) -> Attempt:
    return Attempt(
        number=number,
        verdict=Verdict(color=color, summary=f"{color} verdict",
                        findings=findings or []),
    )


# ── The invariant ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("color", ["red", "yellow"])
def test_engine_cannot_clear_a_failing_verdict(color):
    """An `accept` over a failing rule verdict is discarded, not honoured."""
    llm = FakeLLM({"action": "accept", "severity": "none", "confidence": "high",
                   "rationale": "looks fine to me"})
    d = DecisionEngine(llm=llm).review_attempt(_component(), _attempt(color))

    assert d.action == "escalate"
    assert d.converged is False
    assert d.clamped is True
    assert "clamped" in d.rationale
    # And the original model text survives so the attempt is auditable.
    assert "looks fine to me" in d.rationale


@pytest.mark.parametrize("color", ["red", "yellow"])
def test_engine_cannot_declare_a_failing_component_converged(color):
    llm = FakeLLM({"action": "remediate", "converged": True, "severity": "low",
                   "rationale": "r"})
    d = DecisionEngine(llm=llm).review_attempt(_component(), _attempt(color))
    assert d.converged is False
    assert d.clamped is True


def test_engine_cannot_sink_severity_below_the_evidence():
    """A red is at least high, whatever the model says."""
    llm = FakeLLM({"action": "remediate", "severity": "low",
                   "confidence": "high", "rationale": "r"})
    d = DecisionEngine(llm=llm).review_attempt(_component(), _attempt("red"))
    assert d.severity == "high"


def test_engine_may_escalate_severity_above_the_floor():
    """Escalation is the direction that IS allowed — the point of the engine."""
    llm = FakeLLM({"action": "remediate", "severity": "critical",
                   "confidence": "high", "rationale": "data loss"})
    d = DecisionEngine(llm=llm).review_attempt(_component(), _attempt("yellow"))
    assert d.severity == "critical"      # floor for yellow is medium
    assert d.clamped is False
    assert d.action == "remediate"


def test_accept_is_honoured_on_a_green_verdict():
    llm = FakeLLM({"action": "accept", "severity": "none", "confidence": "high",
                   "rationale": "clean"})
    d = DecisionEngine(llm=llm).review_attempt(_component(), _attempt("green"))
    assert d.action == "accept"
    assert d.clamped is False


def test_unrecognised_action_becomes_escalate_not_approval():
    """A garbled action must not read as permission to move on."""
    llm = FakeLLM({"action": "looks-good", "severity": "high", "rationale": "r"})
    d = DecisionEngine(llm=llm).review_attempt(_component(), _attempt("red"))
    assert d.action == "escalate"
    assert "unrecognised action" in d.rationale


# ── A degraded review must be visibly degraded ───────────────────────────────

def test_llm_failure_falls_back_visibly():
    """Never a silent fallback — `source` and `llm_error` carry the truth."""
    llm = FakeLLM(raises=RuntimeError("llm 429"))
    d = DecisionEngine(llm=llm).review_attempt(_component(), _attempt("red"))
    assert d.source == "heuristic"
    assert "429" in d.llm_error
    assert d.action == "escalate"        # conservative without a reviewer


def test_non_dict_llm_response_falls_back_visibly():
    d = DecisionEngine(llm=FakeLLM(payload=["not", "an", "object"])).review_attempt(
        _component(), _attempt("red"))
    assert d.source == "heuristic"
    assert "expected object" in d.llm_error


class HangingLLM:
    """generate_json blocks forever — the F-2 failure mode (a socket read with
    no timeout stalled the whole --remediate loop mid-pass-1)."""

    def generate_json(self, system: str, user: str):
        import threading
        threading.Event().wait()  # never set; only the daemon-thread bound ends it


def test_hung_llm_call_degrades_to_heuristic_within_the_bound(monkeypatch):
    """A stuck reviewer must not stall the orchestrator (F-2)."""
    import time
    from tests.autonomous.orchestrator import decision as decision_mod
    monkeypatch.setattr(decision_mod, "_LLM_TIMEOUT_SECONDS", 0.2)
    start = time.monotonic()
    d = DecisionEngine(llm=HangingLLM()).review_attempt(_component(), _attempt("red"))
    assert time.monotonic() - start < 5  # returned; did not hang
    assert d.source == "heuristic"
    assert "wall-clock bound" in d.llm_error
    assert d.action == "escalate"        # conservative without a reviewer


def test_hung_llm_also_bounded_on_the_session_review(monkeypatch):
    """review_session goes through the same _ask; a hang there stalls the
    convergence call just as hard as a per-attempt one."""
    import time
    from tests.autonomous.orchestrator import decision as decision_mod
    monkeypatch.setattr(decision_mod, "_LLM_TIMEOUT_SECONDS", 0.2)
    comp = _component()
    comp.attempts.append(_attempt("red", findings=[{"type": "server_error",
                                                    "path": "/api/runs"}]))
    start = time.monotonic()
    sd = DecisionEngine(llm=HangingLLM()).review_session(1, [comp], None)
    assert time.monotonic() - start < 5
    assert sd.source == "heuristic"
    assert "wall-clock bound" in sd.llm_error
    assert sd.converged is False and sd.reason == "continuing"


def test_disabled_engine_reports_why_and_never_calls_the_llm():
    llm = FakeLLM({"action": "accept"})
    engine = DecisionEngine(llm=llm, enabled=False)
    assert "disabled" in engine.availability_reason()
    d = engine.review_attempt(_component(), _attempt("red"))
    assert d.source == "heuristic"
    assert llm.calls == []


def test_heuristic_retries_the_documented_cold_start_once():
    """First /api/ap/inbox-triage miss is a known Drive cold start, not a find."""
    att = _attempt("yellow", findings=[{"type": "timeout",
                                        "path": "/api/ap/inbox-triage"}], number=1)
    d = DecisionEngine(llm=FakeLLM(raises=OSError("no key"))).review_attempt(
        _component(), att)
    assert d.action == "retry"

    # Second attempt is no longer a cold start.
    att2 = _attempt("yellow", findings=[{"type": "timeout",
                                         "path": "/api/ap/inbox-triage"}], number=2)
    d2 = DecisionEngine(llm=FakeLLM(raises=OSError("no key"))).review_attempt(
        _component(), att2)
    assert d2.action == "escalate"


# ── Finding signatures: stable enough that convergence is reachable ──────────

def test_signature_ignores_fields_that_change_every_pass():
    """Timestamps/traces/revisions must not enter the identity, or nothing ever
    matches the previous pass and the loop can never converge."""
    a = {"type": "server_error", "path": "/api/runs", "status": 500,
         "timestamp": "2026-08-18T10:00:00Z", "revision": "sipp-dashboard-00005-8pw"}
    b = {"type": "server_error", "path": "/api/runs", "status": 500,
         "timestamp": "2026-08-18T11:22:33Z", "revision": "sipp-dashboard-00006-abc"}
    assert finding_signature("s", a) == finding_signature("s", b)


def test_signature_ignores_query_strings_but_not_paths():
    same = finding_signature("s", {"type": "e", "path": "/api/runs?limit=1"})
    also = finding_signature("s", {"type": "e", "path": "/api/runs?limit=50"})
    other = finding_signature("s", {"type": "e", "path": "/api/ap/invoices"})
    assert same == also
    assert same != other


def test_component_signatures_are_empty_when_green():
    comp = _component()
    comp.attempts.append(_attempt("green"))
    assert component_signatures(comp) == []


# ── Convergence ──────────────────────────────────────────────────────────────

def _failing(scenario_id: str, path: str = "/api/x") -> Component:
    comp = _component(scenario_id)
    comp.attempts.append(_attempt("red", findings=[{"type": "server_error",
                                                    "path": path, "status": 500}]))
    return comp


def _passing(scenario_id: str) -> Component:
    comp = _component(scenario_id)
    comp.attempts.append(_attempt("green"))
    return comp


def test_all_green_converges_clean_without_asking_the_llm():
    llm = FakeLLM({"converged": False})
    d = DecisionEngine(llm=llm).review_session(1, [_passing("a"), _passing("b")], None)
    assert d.converged and d.reason == "clean" and d.is_clean
    assert llm.calls == []      # nothing to weigh; code decides


def test_identical_findings_two_passes_running_is_stalled_not_clean():
    comps = [_failing("a")]
    prev = {finding_signature("a", {"type": "server_error", "path": "/api/x",
                                    "status": 500})}
    d = DecisionEngine(llm=FakeLLM({"converged": False})).review_session(2, comps, prev)
    assert d.converged is True
    assert d.reason == "stalled"
    assert d.is_clean is False          # terminal, but NOT a pass
    assert "still failing" in d.summary


def test_engine_may_not_converge_while_findings_are_still_moving():
    """The model claiming convergence over a changed finding set is overruled."""
    llm = FakeLLM({"converged": True, "reason": "clean", "summary": "all good"})
    d = DecisionEngine(llm=llm).review_session(2, [_failing("a", "/api/new")],
                                               previous_signatures=set())
    assert d.converged is False
    assert d.reason == "continuing"
    assert "overruled" in d.summary


def test_clean_reason_is_never_returned_while_components_fail():
    llm = FakeLLM({"converged": False, "reason": "clean", "summary": "s"})
    d = DecisionEngine(llm=llm).review_session(1, [_failing("a")], None)
    assert d.reason != "clean"
    assert d.is_clean is False


# ── The outer loop ───────────────────────────────────────────────────────────

def _ctx(**kw) -> SessionContext:
    return SessionContext(session_id="test-session", stack="teststack",
                          remediate=True, phases=[0], **kw)


def test_convergence_loop_stops_at_max_loops(monkeypatch):
    """Findings that change every pass must still terminate at MAX_LOOPS."""
    counter = {"n": 0}

    def fake_run_component(comp, ctx, browser=None, engine=None):
        counter["n"] += 1
        # A different path each pass, so the signature set never repeats and
        # the "stalled" shortcut cannot fire.
        comp.attempts.append(_attempt("red", findings=[
            {"type": "server_error", "path": f"/api/x{counter['n']}", "status": 500}]))
        return comp

    monkeypatch.setattr(loop_mod, "run_component", fake_run_component)
    engine = DecisionEngine(llm=FakeLLM({"converged": False, "reason": "continuing",
                                         "summary": "s"}))
    history = loop_mod.run_until_convergence(_ctx(), [_component("a")],
                                             engine=engine)

    assert len(history) == MAX_LOOPS == 3
    assert history[-1].decision.converged is False
    assert history[-1].decision.reason == "max_loops"
    assert history[-1].is_clean is False


def test_convergence_loop_stops_early_when_clean(monkeypatch):
    def fake_run_component(comp, ctx, browser=None, engine=None):
        comp.attempts.append(_attempt("green"))
        return comp

    monkeypatch.setattr(loop_mod, "run_component", fake_run_component)
    history = loop_mod.run_until_convergence(
        _ctx(), [_component("a")], engine=DecisionEngine(llm=FakeLLM({})))
    assert len(history) == 1
    assert history[0].is_clean is True


def test_report_only_sessions_do_not_burn_three_identical_passes(monkeypatch):
    """Nothing changes between passes when nothing is patched — say so once."""
    def fake_run_component(comp, ctx, browser=None, engine=None):
        comp.attempts.append(_attempt("red", findings=[{"type": "e", "path": "/api/x"}]))
        return comp

    monkeypatch.setattr(loop_mod, "run_component", fake_run_component)
    ctx = SessionContext(session_id="s", stack="t", remediate=False, phases=[0])
    history = loop_mod.run_until_convergence(
        ctx, [_component("a")], engine=DecisionEngine(llm=FakeLLM(
            {"converged": False, "reason": "continuing", "summary": "s"})))

    assert len(history) == 1
    assert history[0].decision.reason == "report_only"
    assert history[0].is_clean is False      # terminal, still not a pass


def test_second_pass_actually_re_exercises_every_component(monkeypatch):
    """Attempts must be cleared between passes.

    Without the reset, pass 2 starts already at the MAX_LOOP cap, exercises
    nothing, produces an unchanged finding set and reports "stalled" — a
    converged-looking result from a loop that never ran.
    """
    seen: list[int] = []

    def fake_run_component(comp, ctx, browser=None, engine=None):
        seen.append(len(comp.attempts))
        comp.attempts.append(_attempt("red", findings=[
            {"type": "e", "path": f"/api/{len(seen)}"}]))
        return comp

    monkeypatch.setattr(loop_mod, "run_component", fake_run_component)
    comp = _component("a")
    loop_mod.run_until_convergence(
        _ctx(), [comp],
        engine=DecisionEngine(llm=FakeLLM({"converged": False,
                                           "reason": "continuing", "summary": "s"})))

    assert seen == [0, 0, 0], "each pass must start from a clean attempt list"
    assert len(comp.history) == 2, "completed passes are retained for the report"


def test_artifacts_dir_is_a_path_not_the_dashboard_url():
    ctx = _ctx()
    ctx.stack_url = "https://dashboard.example.com"
    out = loop_mod.artifacts_dir(ctx)
    assert out.name == "test-session"
    assert "https:" not in str(out)
