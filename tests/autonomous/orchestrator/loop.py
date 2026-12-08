"""Orchestrator loop engine — two nested loops, each capped in exactly one place.

    MAX_LOOP   attempts on one component inside a pass   (config.MAX_LOOP)
    MAX_LOOPS  passes over the whole corpus              (config.MAX_LOOPS)

Inner loop (``run_component``) — the algorithm from
``docs/closed_loop_test_algorithm.md``, now with the decision engine reviewing
every attempt in real time:

    for i in range(1, MAX_LOOP + 1):
        att = exercise(comp, i, ctx)
        att.decision = engine.review_attempt(comp, att)   # real-time review
        if att.verdict.green: break
        if decision says stop / escalate / accept: break
        if decision says retry: continue                  # no patch, run again
        if not ctx.remediate: break
        att.remediation = remediate(...)
        if not applied: break

Outer loop (``run_until_convergence``) — a component can pass in isolation and
still be broken by another component's remediation, so convergence is a
property of the corpus. Each pass re-exercises everything, diffs its findings
against the previous pass, and asks the engine whether another pass would tell
us anything new.

**Converged is not a synonym for passed.** ``clean`` means everything is green.
``stalled`` means the same findings keep coming back unchanged — the loop has
stopped learning, which is a reason to stop looping and NOT a reason to call
the run good. ``max_loops`` means we ran out of passes with findings still
moving. Only ``clean`` exits 0.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import structlog

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tests.autonomous.orchestrator.config import (
    IAP_REFRESH_THRESHOLD_SECONDS,
    MAX_LOOP,
    MAX_LOOPS,
    PASS_BUDGET_SECONDS,
)
from tests.autonomous.orchestrator.decision import (
    DecisionEngine,
    session_signatures,
)
from tests.autonomous.orchestrator.model import (
    Attempt,
    Component,
    LoopRecord,
    Remediation,
    SessionContext,
)

logger = structlog.get_logger(__name__)

# Decisions that end the inner loop without spending a remediation attempt.
_TERMINAL_ACTIONS = {"accept", "escalate", "stop"}


def artifacts_dir(ctx: SessionContext) -> Path:
    """Where this session's screenshots land. Gitignored (real tenant data).

    Not ``ctx.stack_url`` — that is an https URL, and passing it where a
    directory was expected created a literal ``https:/...`` tree next to the
    repo on every run.
    """
    return ROOT / "tests" / "autonomous" / "artifacts" / ctx.session_id


# ── Outer loop: converge the corpus ──────────────────────────────────────────

def run_until_convergence(
    ctx: SessionContext,
    components: list[Component],
    browser=None,
    engine: DecisionEngine | None = None,
    max_loops: int = MAX_LOOPS,
) -> list[LoopRecord]:
    """Re-run the corpus until it converges or ``max_loops`` passes are spent."""
    engine = engine or DecisionEngine()
    reason = engine.availability_reason()
    if reason:
        logger.warning("Decision engine degraded", reason=reason)
    else:
        logger.info("Decision engine ready (LLM review active)")

    # Report what memory this session has BEFORE it runs, so a run without it
    # is visibly a run without it rather than one that behaves like a first
    # session forever.
    try:
        from tests.autonomous.orchestrator.learning import learning_status
        status = learning_status()
        logger.info("Learning layer", vector_store=status["vector_store"],
                    usage_rows=status["usage_rows"],
                    reason=status["reason"] or "ready")
    except Exception as exc:          # pragma: no cover - env dependent
        logger.debug("learning status unavailable", error=str(exc))

    history: list[LoopRecord] = []
    previous: set[str] | None = None

    structlog.contextvars.bind_contextvars(session=ctx.session_id)
    if ctx.session_log:
        ctx.session_log.event("session_start", session=ctx.session_id,
                              stack=ctx.stack, phases=ctx.phases,
                              remediate=ctx.remediate,
                              components=len(components))

    for loop_index in range(1, max_loops + 1):
        t0 = time.perf_counter()
        logger.info("Pass starting", loop=loop_index, of=max_loops,
                    components=len(components))
        if ctx.heartbeat:
            ctx.heartbeat.update(loop=loop_index, component="", attempt=0)
        if ctx.session_log:
            ctx.session_log.event("pass_start", loop=loop_index, of=max_loops)

        # Archive the previous pass HERE rather than at the end of it, so the
        # FINAL pass's attempts are still on the components when the caller
        # reports. Resetting on the way out wiped them, and every component
        # then rendered as NOATTEMPT with a passed count of 0.
        if loop_index > 1:
            _reset_for_next_pass(components)

        for n, comp in enumerate(components, start=1):
            # A pass has a wall-clock budget. Without one, a stall costs the
            # rest of the night (the F-2 hang) and a systematic slowdown
            # (every LLM call timing out) silently triples the session. The
            # break is LOUD and the pass is marked short — a bounded pass that
            # says so beats an unbounded pass nobody is reading.
            elapsed = time.perf_counter() - t0
            if elapsed > PASS_BUDGET_SECONDS:
                logger.error("Pass budget exceeded — ending pass early",
                             loop=loop_index, elapsed_s=round(elapsed),
                             budget_s=PASS_BUDGET_SECONDS,
                             completed=n - 1, total=len(components))
                if ctx.session_log:
                    ctx.session_log.event("pass_budget_exceeded",
                                          loop=loop_index,
                                          elapsed_s=round(elapsed),
                                          completed=n - 1,
                                          total=len(components))
                break
            if ctx.heartbeat:
                ctx.heartbeat.update(loop=loop_index,
                                     component=f"{comp.scenario_id} ({n}/{len(components)})")
            run_component(comp, ctx, browser, engine)

        decision = engine.review_session(loop_index, components, previous)
        record = LoopRecord(
            loop_index=loop_index,
            decision=decision,
            duration_secs=time.perf_counter() - t0,
            passed=sum(1 for c in components if c.passed),
            total=len(components),
            signatures=sorted(session_signatures(components)),
            engine_source=decision.source,
        )
        history.append(record)

        # Teach the store what this pass found and what it turned out to be.
        # This is the half that makes the loop improve instead of repeat.
        try:
            from tests.autonomous.orchestrator.learning import record_pass
            taught = record_pass(components, ctx.session_id)
            if taught:
                record.learned_documents = taught
        except Exception as exc:      # pragma: no cover - env dependent
            logger.debug("learning write skipped", error=str(exc))

        logger.info(
            "Pass complete",
            loop=loop_index,
            passed=record.passed,
            total=record.total,
            converged=decision.converged,
            reason=decision.reason,
            new=len(decision.new_findings),
            resolved=len(decision.resolved_findings),
            carried=len(decision.carried_findings),
        )
        if ctx.session_log:
            ctx.session_log.event(
                "pass_complete", loop=loop_index, passed=record.passed,
                total=record.total, converged=decision.converged,
                reason=decision.reason, new=len(decision.new_findings),
                resolved=len(decision.resolved_findings),
                carried=len(decision.carried_findings),
                duration_s=round(record.duration_secs, 1),
            )

        if decision.converged:
            break

        # Report-only sessions change nothing between passes, so a second pass
        # can only reproduce the first. Stop, and say that is why — burning
        # three identical passes would look like diligence and be noise.
        if not ctx.remediate:
            decision.converged = True
            decision.reason = "report_only"
            decision.summary = (
                f"Pass {loop_index}: report-only session (no remediation), so a "
                f"further pass would re-run identical code against identical "
                f"state. {record.total - record.passed} component(s) still failing."
            )
            break

        previous = set(record.signatures)
    else:
        # Loop exhausted with findings still moving.
        if history:
            last = history[-1].decision
            last.converged = False
            last.reason = "max_loops"
            last.summary = (
                f"{max_loops} passes spent without convergence; findings were "
                f"still changing on the final pass. " + last.summary
            )

    if ctx.session_log and history:
        final = history[-1].decision
        ctx.session_log.event("session_end", converged=final.converged,
                              reason=final.reason, passes=len(history))
    structlog.contextvars.unbind_contextvars("session")
    return history


def _reset_for_next_pass(components: list[Component]) -> None:
    """Clear per-pass attempt state, keeping the pass's history on the record.

    Attempts accumulate on the Component across a pass; without this the second
    pass would start already at the MAX_LOOP cap and exercise nothing, which
    presents as "everything converged" from a loop that never ran.
    """
    for comp in components:
        comp.history.append(list(comp.attempts))
        comp.attempts = []


# ── Inner loop: one component, up to MAX_LOOP attempts ───────────────────────

def run_session(
    ctx: SessionContext,
    components: list[Component],
    browser=None,
    engine: DecisionEngine | None = None,
) -> list[Component]:
    """One pass over every component. Kept for callers that want a single pass."""
    engine = engine or DecisionEngine()
    logger.info(
        "Orchestrator pass starting",
        session=ctx.session_id,
        phases=ctx.phases,
        remediate=ctx.remediate,
        promote=ctx.promote,
        component_count=len(components),
    )
    for comp in components:
        run_component(comp, ctx, browser, engine)
    logger.info("Orchestrator pass complete", session=ctx.session_id)
    return components


def run_component(
    comp: Component,
    ctx: SessionContext,
    browser=None,
    engine: DecisionEngine | None = None,
) -> Component:
    """Run one component through the MAX_LOOP attempt cycle.

    This is the function injected with fakes in
    ``test_orchestrator_e2e_fake.py``.
    """
    engine = engine or DecisionEngine()

    for i in range(1, MAX_LOOP + 1):
        # Correlation keys: every log line inside this attempt carries
        # scenario+attempt, so log lines, ledger findings, artifacts and
        # report rows join by key rather than by reading timestamps.
        structlog.contextvars.bind_contextvars(scenario=comp.scenario_id,
                                               attempt=i)
        _ensure_browser_session(ctx, browser)
        t0 = time.perf_counter()
        att = exercise(comp, i, ctx, browser)
        att.duration_secs = time.perf_counter() - t0

        # Real-time review, grounded in what past sessions learned and what
        # humans actually do. Retrieval is best-effort: with no vector store
        # the context is "" and the engine reviews on evidence alone.
        context = ""
        try:
            from tests.autonomous.orchestrator.learning import context_for
            context = context_for(comp, att)
        except Exception as exc:      # pragma: no cover - env dependent
            logger.debug("learning retrieval skipped", error=str(exc))
        att.decision = engine.review_attempt(comp, att, context=context)
        comp.attempts.append(att)

        logger.info(
            "Attempt complete",
            component=comp.scenario_id,
            attempt=i,
            verdict=att.verdict.color,
            action=att.decision.action,
            severity=att.decision.severity,
            source=att.decision.source,
            clamped=att.decision.clamped,
            duration=round(att.duration_secs, 1),
            navigated_to=(att.evidence[0].get("navigated_to") if att.evidence else None),
        )
        if ctx.heartbeat:
            ctx.heartbeat.update(component=comp.scenario_id, attempt=i,
                                 verdict=att.verdict.color)
        if ctx.session_log:
            ctx.session_log.event(
                "attempt",
                scenario=comp.scenario_id, attempt=i,
                verdict=att.verdict.color, action=att.decision.action,
                severity=att.decision.severity, source=att.decision.source,
                duration_s=round(att.duration_secs, 1),
                navigated_to=(att.evidence[0].get("navigated_to")
                              if att.evidence else None),
                findings=[f.get("type") for f in att.verdict.findings][:10],
                # Ground truth for no_correlation triage: which /api/ calls
                # the page ACTUALLY made this attempt (path + status only).
                api_calls=[
                    {"path": r.get("url", "").split("?")[0].split("/", 3)[-1][:60],
                     "status": r.get("status")}
                    for r in (att.evidence[0].get("api_responses", [])
                              if att.evidence else [])
                ][:25],
            )

        if att.verdict.color == "green":
            logger.info("Component passed, breaking loop", component=comp.scenario_id)
            break

        if not att.verdict.remediable:
            logger.info("Verdict not remediable, breaking loop",
                        component=comp.scenario_id, verdict=att.verdict.color)
            break

        if att.decision.action == "retry":
            # A documented transient (cold-start Drive walk, splash race). Run
            # the same scenario again WITHOUT patching anything — patching a
            # transient is how a deliberate pause becomes a regression.
            logger.info("Decision: retry without remediation",
                        component=comp.scenario_id,
                        rationale=att.decision.rationale[:200])
            continue

        if att.decision.action in _TERMINAL_ACTIONS:
            logger.info("Decision ends the loop",
                        component=comp.scenario_id,
                        action=att.decision.action,
                        rationale=att.decision.rationale[:200])
            break

        if not ctx.remediate:
            break

        att.remediation = remediate(comp, att, ctx)
        if not att.remediation.applied:
            logger.warning("Remediation failed to apply",
                           component=comp.scenario_id,
                           error=att.remediation.error)
            break

    structlog.contextvars.unbind_contextvars("scenario", "attempt")
    return comp


def _ensure_browser_session(ctx: SessionContext, browser) -> None:
    """Keep the browser authenticated for the attempt that is about to run.

    Two ways the 2026-08-19 session went blind, both now checked per attempt:
    the bearer token minted at session start expired (~1h life against a
    3.5h session), and the SPA bounced to the login card and stayed there —
    2.6 hours of screenshots of a login form, reported as telemetry yellows.
    Refresh re-mints via session_ctx.mint_token and reloads the dashboard;
    a refresh that fails logs loudly and lets the attempt run, because the
    login_page evidence + auth_session_lost verdict now name the state.
    """
    if browser is None:
        return
    if not ctx.token:
        # No token was ever minted — a fake-browser unit run or a local
        # target. There is no session to keep alive, and minting here would
        # put a gcloud call inside every offline test.
        return
    from tests.autonomous.orchestrator.session_ctx import mint_token, needs_refresh

    try:
        stale = needs_refresh(ctx.token, IAP_REFRESH_THRESHOLD_SECONDS)
    except Exception:
        stale = True
    lost = False
    if not stale:
        try:
            lost = bool(browser.is_login_page())
        except Exception:
            lost = False
    if not (stale or lost):
        return

    reason = "token expiring" if stale else "login page detected"
    try:
        token, expiry = mint_token(ctx.stack)
        ctx.token, ctx.token_expiry = token, expiry
        browser.refresh_token(token)
        browser.dismiss_splash()
        logger.info("Browser session refreshed", reason=reason)
        if ctx.session_log:
            ctx.session_log.event("session_refreshed", reason=reason)
    except Exception as exc:
        logger.error("Browser session refresh failed", reason=reason,
                     error=str(exc))
        if ctx.session_log:
            ctx.session_log.event("session_refresh_failed", reason=reason,
                                  error=str(exc))


def exercise(
    comp: Component,
    attempt_num: int,
    ctx: SessionContext,
    browser=None,
) -> Attempt:
    """Exercise one component — collect evidence and produce a rule verdict.

    Phase 0: portal health (via session_ctx)
    Phase 2: GUI sweep (via browser) + telemetry correlation
    """
    att = Attempt(number=attempt_num)

    from tests.autonomous.orchestrator.evidence import (
        TELEMETRY_PROPAGATION_WAIT_SECONDS,
        collect_browser_evidence,
        collect_telemetry,
    )
    from tests.autonomous.orchestrator.verdict import (
        composite_verdict,
        review_browser_evidence,
        review_telemetry_evidence,
    )

    # Marker BEFORE the browser action (so the log search's lower bound
    # doesn't miss it), but the ACTION and the SEARCH must not swap order.
    # This used to search Cloud Logging first and drive the browser second —
    # querying for a request that hadn't happened yet. It reliably found
    # nothing for every scenario except the one whose telemetry path (
    # /api/stats) happens to load on the landing page the browser was
    # already sitting on, which is exactly the pattern that exposed the bug:
    # every scenario checking a DIFFERENT path failed identically, while the
    # two checking /api/stats passed by coincidence, not because their own
    # action was ever observed.
    marker = datetime.now(timezone.utc).isoformat()

    browser_evidence = {}
    if browser and 2 in getattr(ctx, "phases", [2]):
        browser_evidence = collect_browser_evidence(
            browser=browser,
            tab=comp.tab,
            artifacts_dir=artifacts_dir(ctx),
            scenario_id=comp.scenario_id,
            actions=comp.actions,
        )
        # Cloud Run request logs take a few seconds to reach Cloud Logging;
        # querying immediately after the click races the log pipeline even
        # with the ordering fixed. Only worth the wait when a browser action
        # actually just happened — Phase-0-only (no browser) runs skip it.
        time.sleep(TELEMETRY_PROPAGATION_WAIT_SECONDS)

    att.telemetry = collect_telemetry(
        stack=ctx.stack,
        marker=marker,
        telemetry_paths=comp.telemetry_paths,
    )

    # Kept on the attempt (not just consumed transiently) so a run can be
    # verified directly — e.g. that navigation actually happened — instead of
    # inferred from the pass/fail pattern. `navigated_to` was computed by
    # collect_browser_evidence and then silently discarded here for every
    # run until now; the only way to check the navigation fix worked was to
    # cross-reference each scenario's telemetry path against which ones
    # turned green, which proves it indirectly at best.
    att.evidence = [browser_evidence] if browser_evidence else []

    tv = review_telemetry_evidence(comp, att.telemetry)
    if browser_evidence:
        att.verdict = composite_verdict(tv, review_browser_evidence(browser_evidence))
    else:
        att.verdict = tv
    return att


def remediate(comp: Component, att: Attempt, ctx: SessionContext) -> Remediation:
    """Record the finding, root-cause it, and run the L2 verify rung.

    Three steps, each degrading visibly rather than silently:

    1. Ledger — the finding is recorded whatever else happens, with the
       decision engine's suspect files riding along so the ledger records what
       the reviewer actually believed rather than a bare path list.
    2. RCA — the orchestrator LLM reads the telemetry evidence for a root
       cause. Bounded by the same wall-clock budget as the decision engine
       (F-2: an unbounded LLM call in this path hung the whole loop), falling
       back to the deterministic RCA when it times out or errors.
    3. Ladder — L2 ONLY: deploy ``ctx.candidate_image`` as a --no-traffic
       tagged revision and require Ready. The autonomous path NEVER promotes —
       L3 stays behind the human gate in tests/autonomous/tools/verify.py
       (same line as extract_covenants.py: the machine proposes, a human
       switches live traffic). Without a candidate image there is nothing new
       to verify, so the rung is skipped with a named reason, not faked.
    """
    from tests.autonomous.orchestrator.decision import (
        _LLM_TIMEOUT_SECONDS,
        _TIMED_OUT,
        _call_bounded,
    )
    from tests.autonomous.orchestrator.rca import analyze_telemetry_failure
    from tests.autonomous.orchestrator.runs import record_finding

    decision = att.decision

    # ── 2. Root cause (bounded LLM, deterministic fallback) ──────────────────
    llm = None
    try:
        from tests.autonomous.orchestrator.rca import orchestrator_llm
        llm = orchestrator_llm()
    except Exception as exc:
        logger.warning("RCA LLM unavailable, using fallback", error=str(exc))
    rca = _call_bounded(
        lambda: analyze_telemetry_failure(att.telemetry, comp.scenario_id, llm=llm),
        _LLM_TIMEOUT_SECONDS,
    ) if llm else None
    if rca in (None, _TIMED_OUT):
        if rca is _TIMED_OUT:
            logger.warning("RCA LLM call timed out; using fallback",
                           timeout_s=_LLM_TIMEOUT_SECONDS)
        rca = analyze_telemetry_failure(att.telemetry, comp.scenario_id, llm=None)

    # Suspect files: the reviewer's list first, the RCA's appended — the ledger
    # should carry both beliefs, attributed by order.
    suspects = list(decision.suspect_files) if decision else []
    for f in str(rca.get("suspect_files", "")).split(","):
        f = f.strip()
        if f and f not in suspects:
            suspects.append(f)

    # ── 1. Ledger ────────────────────────────────────────────────────────────
    finding_id = record_finding(
        session=ctx.session_id,
        scenario=comp.scenario_id,
        severity=decision.severity if decision else (
            "high" if att.verdict.is_red else "medium"
        ),
        log_evidence=str(att.telemetry[:2])[:500],
        suspect_files=", ".join(suspects),
    )

    logger.info(
        "Remediation recorded",
        finding=finding_id,
        component=comp.scenario_id,
        attempt=att.number,
        source=decision.source if decision else "none",
        root_cause=str(rca.get("root_cause", ""))[:200],
    )

    summary = (
        f"Finding {finding_id} recorded for {comp.scenario_id}"
        + (f" — {decision.rationale[:200]}" if decision else "")
        + f" | RCA: {str(rca.get('root_cause', 'unknown'))[:200]}"
    )

    # ── 3. Verify ladder — L2 only, never promote ────────────────────────────
    if not ctx.candidate_image:
        return Remediation(
            applied=bool(finding_id),
            patch_summary=summary + " | ladder skipped: no --candidate-image",
        )

    from tests.autonomous.orchestrator import ladder

    tag_num = int(datetime.now(timezone.utc).strftime("%H%M%S"))
    l2 = ladder.l2_tagged_revision(ctx.candidate_image, tag_num)
    if not l2.success:
        logger.warning("L2 verify rung failed", component=comp.scenario_id,
                       error=l2.error)
        return Remediation(
            applied=False,
            patch_summary=summary,
            error=f"L2 rung failed: {l2.error}",
        )

    logger.info("L2 verify rung passed", component=comp.scenario_id,
                revision=l2.revision)
    return Remediation(
        applied=bool(finding_id),
        revision=l2.revision,
        patch_summary=summary + f" | L2 Ready: {l2.revision} (no traffic)",
    )
