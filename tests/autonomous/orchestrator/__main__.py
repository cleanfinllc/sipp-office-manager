"""Orchestrator entry point — CLI interface.

Usage:
    python3 -m tests.autonomous.orchestrator --stack <s> --phase 0,2 --no-remediate
    python3 -m tests.autonomous.orchestrator --stack <s> --phase 0,2 --remediate
    python3 -m tests.autonomous.orchestrator --stack <s> --phase 0,1,2 --remediate --promote

The session runs the whole corpus up to ``--max-loops`` times (default 3),
reviewing every attempt with the LLM decision engine and stopping as soon as a
further pass would tell it nothing new.

Exit codes — only a genuinely clean run is 0:
    0  converged clean: every component green
    2  finished, but with failures (stalled / report-only / findings remain)
    3  ran out of passes with findings still moving (no convergence)
    1  the session could not run (no scenarios, bad arguments)
"""

from __future__ import annotations

import argparse
import os
import structlog
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

# GEMINI_API_KEY (and anything else local-only) lives in .env.local,
# gitignored, never in config/llm.json — that file is tracked and read by
# tests/test_no_business_data_in_configs.py + CI's gitleaks scan, so a key
# committed there is a leaked credential, not a config value. This is the
# only thing in the orchestrator that needs a real secret; everything else
# (autotest_llm_provider/autotest_llm_model) is a model CHOICE, not a key,
# and stays in config/llm.json. Same pattern as core/ae_analyst.py's own
# load_dotenv() — without this, running `python3 -m
# tests.autonomous.orchestrator` directly (as opposed to under pytest, where
# conftest.py loads it) never sees .env.local at all.
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env.local")
except Exception:
    pass
sys.path.insert(0, str(ROOT))

from tests.autonomous.orchestrator.config import (
    DEFAULT_PHASE,
    DEFAULT_SPLASH_MS,
    DEFAULT_STACK,
    MAX_LOOP,
    MAX_LOOPS,
)
from tests.autonomous.orchestrator.decision import DecisionEngine
from tests.autonomous.orchestrator.discovery import discovered_scenarios
from tests.autonomous.orchestrator.loop import run_until_convergence
from tests.autonomous.orchestrator.model import SessionContext
from tests.autonomous.orchestrator.scenarios import load_scenario
from tests.autonomous.orchestrator.session_ctx import (
    mint_token,
    resolve_dashboard_url,
)

logger = structlog.get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Closed-loop autonomous test orchestrator",
    )
    p.add_argument("--stack", default=DEFAULT_STACK, help="Pulumi stack (default: PULUMI_STACK, else tenant.json tenant_id)")
    p.add_argument(
        "--phase", default=DEFAULT_PHASE,
        help="Comma-separated phase numbers (0=preflight, 1=launch, 2=gui+sweep)",
    )
    p.add_argument("--no-remediate", dest="remediate", action="store_false",
                    default=True, help="Skip remediation (report-only)")
    p.add_argument("--remediate", action="store_true", default=True,
                    help="Apply remediation (default)")
    p.add_argument("--promote", action="store_true", default=False,
                    help="Enable live-traffic promote (S7)")
    p.add_argument("--candidate-image", default="",
                    help="Pre-built image (registry digest/tag) for the L2 "
                         "no-traffic verify rung during remediation; without "
                         "it the ladder is skipped with a named reason")
    p.add_argument("--max-loop", type=int, default=MAX_LOOP,
                    help=f"Max attempts per component within a pass (default: {MAX_LOOP})")
    p.add_argument("--max-loops", type=int, default=MAX_LOOPS,
                    help=f"Max full-corpus passes before giving up on convergence "
                         f"(default: {MAX_LOOPS})")
    p.add_argument("--no-decision-engine", dest="decision_engine",
                    action="store_false", default=True,
                    help="Disable LLM review; decisions fall back to the "
                         "conservative heuristic and every Decision says so")
    p.add_argument("--splash-ms", type=int, default=DEFAULT_SPLASH_MS,
                    help=f"Splash dismiss delay in ms (default: {DEFAULT_SPLASH_MS})")
    p.add_argument("--scenario", default=None,
                    help="Run a single scenario by ID (default: all)")
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    # Parse phases
    phases = [int(x.strip()) for x in args.phase.split(",") if x.strip()]

    # Create session context
    session_id = datetime.now(timezone.utc).strftime("auto-%Y%m%dT%H%M%SZ")
    token, token_expiry = mint_token(args.stack)
    url = resolve_dashboard_url(args.stack)

    ctx = SessionContext(
        session_id=session_id,
        stack=args.stack,
        max_loop=args.max_loop,
        phases=phases,
        remediate=args.remediate,
        promote=args.promote,
        report_only=not args.remediate,
        stack_url=url,
        token=token,
        token_expiry=token_expiry,
        splash_ms=args.splash_ms,
        max_loops=args.max_loops,
        decision_engine=args.decision_engine,
        candidate_image=args.candidate_image,
    )

    logger.info(
        "Orchestrator starting",
        session=session_id,
        stack=args.stack,
        phases=phases,
        remediate=args.remediate,
        promote=args.promote,
        url=url,
    )

    # Discover and load scenarios
    scenario_paths = discovered_scenarios()
    if args.scenario:
        scenario_paths = [
            p for p in scenario_paths if p.stem == args.scenario
        ]
        if not scenario_paths:
            logger.error("Scenario not found", scenario=args.scenario)
            return 1

    components = []
    for path in scenario_paths:
        comp = load_scenario(path)
        if comp:
            components.append(comp)

    # opt_in scenarios mutate production and cannot clean up after themselves,
    # so they run only when the operator NAMES one. Skipping them silently
    # would be the same defect in the other direction, so say what was held
    # back and why.
    if not args.scenario:
        held = [c.scenario_id for c in components if c.opt_in]
        components = [c for c in components if not c.opt_in]
        for sid in held:
            print(f"  held back (opt-in only, mutates production without a "
                  f"cleanup path): {sid}")

    if not components:
        logger.warning("No scenarios loaded — nothing to do")
        return 0

    logger.info("Scenarios loaded", count=len(components))

    # Phase 0: portal health (already done via session creation)
    # Phase 2: browser (if enabled)
    browser = None
    if 2 in phases:
        from tests.autonomous.orchestrator.browser import OrchestratorBrowser

        browser = OrchestratorBrowser(headless=True, splash_ms=ctx.splash_ms)
        try:
            browser.start(token=ctx.token, dashboard_url=ctx.stack_url)
            browser.dismiss_splash()
        except Exception as exc:
            # Phase 2 without a browser is not a degraded run, it is a
            # different run: every scenario becomes telemetry-only and yellows
            # as no_correlation, which reads as 21 findings instead of one
            # environment failure. Refuse to produce that corpus (run 2 of
            # 2026-08-19 would have burned hours doing exactly this).
            logger.error("Browser start failed — phase 2 cannot run",
                         error=str(exc))
            return 3

    # ── Learning layer: order the corpus by what humans actually use, and
    # name what they use that nothing covers. Both degrade to no-ops. ────────
    try:
        from tests.autonomous.orchestrator.learning import (
            coverage_gaps, learning_status, prioritise, refresh_human_journeys,
        )
        lstatus = learning_status()
        print(f"  learning layer : vector_store={lstatus['vector_store']} "
              f"usage_hits={lstatus['usage_rows']}"
              + (f" — {lstatus['reason']}" if lstatus["reason"] else ""))
        refresh_human_journeys()
        ordered = prioritise(components)
        if [c.scenario_id for c in ordered] != [c.scenario_id for c in components]:
            print(f"  corpus ordered by human traffic; first: "
                  f"{', '.join(c.scenario_id for c in ordered[:3])}")
            components = ordered
        for gap in coverage_gaps(components):
            print(f"  COVERAGE GAP [{gap['kind']}] {gap['path']} "
                  f"(tab {gap['tab'] or '?'}, {gap['hits']} hits, "
                  f"{gap['users']} user(s))"
                  + (f" status {gap['status']}" if gap.get("status") else "")
                  + " — no scenario covers this")
    except Exception as exc:
        logger.debug("learning layer unavailable", error=str(exc))

    # Build the decision engine up-front so a degraded run announces itself
    # BEFORE the corpus runs, not in a footnote after it.
    engine = DecisionEngine(enabled=args.decision_engine)
    degraded = engine.availability_reason()
    if degraded:
        print(f"  decision engine: DEGRADED — {degraded}")
    else:
        print("  decision engine: LLM review active")

    # Liveness: a durable JSONL event log next to the screenshots (a session
    # must record itself — the only trace of the 2026-08-19 run was an ad-hoc
    # stdout redirect), and a heartbeat/watchdog so a stalled loop says so
    # and exits 3 instead of idling forever.
    from tests.autonomous.orchestrator.loop import artifacts_dir
    from tests.autonomous.orchestrator.session_log import Heartbeat, SessionLog
    ctx.session_log = SessionLog(artifacts_dir(ctx))
    ctx.heartbeat = Heartbeat(session_log=ctx.session_log)
    ctx.heartbeat.start()
    print(f"  session log    : {ctx.session_log.path}")

    # Run the convergence loop
    try:
        history = run_until_convergence(
            ctx, components, browser=browser, engine=engine,
            max_loops=args.max_loops,
        )
    finally:
        ctx.heartbeat.stop()
        if browser:
            browser.close()

    passed = sum(1 for c in components if c.passed)
    attempted = sum(1 for c in components if c.attempt_count > 0)
    final = history[-1].decision if history else None

    logger.info(
        "Orchestrator completed",
        session=session_id,
        passes=len(history),
        passed=passed,
        attempted=attempted,
        total=len(components),
        converged=bool(final and final.converged),
        reason=final.reason if final else "no-passes",
    )

    # ── Summary ──────────────────────────────────────────────────────────────
    print(f"\nPasses run: {len(history)}/{args.max_loops}")
    for rec in history:
        d = rec.decision
        print(f"  pass {rec.loop_index}: {rec.passed}/{rec.total} green  "
              f"[{d.reason}]  +{len(d.new_findings)} new / "
              f"-{len(d.resolved_findings)} resolved / "
              f"={len(d.carried_findings)} carried  (review: {d.source}"
              + (f", learned {rec.learned_documents}" if rec.learned_documents else "")
              + ")")

    print("\nComponents:")
    for comp in components:
        v = comp.latest_verdict
        status = v.color.upper() if v else "NOATTEMPT"
        last_att = comp.attempts[-1] if comp.attempts else None
        dec = last_att.decision if last_att else None
        action = f"  -> {dec.action}" if dec else ""
        if dec and dec.clamped:
            action += " (engine tried to clear a failing verdict; clamped)"
        # Direct evidence the navigation fix actually ran, not an inference
        # from which paths happened to turn green — that used to be the only
        # way to check it, and it only works after the fact and only for
        # scenarios with a distinctive telemetry path.
        nav = last_att.evidence[0].get("navigated_to") if last_att and last_att.evidence else None
        nav_note = f"  [nav: {nav}]" if nav else ("  [nav: none]" if last_att and last_att.evidence else "")
        print(f"  [{status:>9}] {comp.scenario_id}: "
              f"{v.summary if v else 'not attempted'}{action}{nav_note}")

    if final:
        print(f"\nConvergence: {final.reason} — {final.summary}")

    # In-cloud (sipp-autotest job): the container filesystem dies with the
    # execution, so the session's evidence — session.jsonl, screenshots,
    # findings — must leave the box. Same GCS bucket the other jobs use.
    # Best-effort by design: an upload failure must not change the exit code,
    # but it must be LOUD in the job log.
    bucket = os.environ.get("GCS_BUCKET", "").strip()
    if bucket and os.environ.get("CLOUD_RUN_JOB"):
        try:
            # The library, not the gcloud CLI — the jobs image carries no
            # gcloud binary (nothing else in a job shells it).
            from google.cloud import storage as gcs
            from tests.autonomous.orchestrator.loop import artifacts_dir
            art = artifacts_dir(ctx)
            client = gcs.Client()
            bkt = client.bucket(bucket)
            n = 0
            for f in sorted(art.rglob("*")):
                if f.is_file():
                    bkt.blob(f"autotest/{art.name}/{f.relative_to(art)}"
                             ).upload_from_filename(str(f))
                    n += 1
            print(f"\nArtifacts uploaded: {n} file(s) -> "
                  f"gs://{bucket}/autotest/{art.name}/")
        except Exception as exc:
            logger.error("Artifact upload failed", error=str(exc))

    if attempted == 0:
        print("\nNo components were exercised. Check scenario files and phases.")
        return 1

    # Only a clean convergence is a pass. "stalled" and "report_only" are
    # terminal, not green — reporting them as success is exactly the
    # weakened-check pattern this harness exists to catch.
    if final and final.reason == "clean":
        return 0
    if final and final.reason == "max_loops":
        return 3
    return 2


if __name__ == "__main__":
    raise SystemExit(main())


# ── Re-export run_component for the fake-driven e2e test ────────────────────
# ``test_orchestrator_e2e_fake.py`` injects ``FakeBrowser`` / ``FakeTelemetry``
# / ``FakeLLM`` / ``FakeLadder`` into the REAL ``loop.run_component()``.
from tests.autonomous.orchestrator.loop import run_component  # noqa: E402, F401
