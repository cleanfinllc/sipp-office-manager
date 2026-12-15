"""LLM decision engine — real-time review of every attempt and every pass.

``verdict.py`` answers *what the evidence literally shows* with fixed rules.
This module answers *what to do about it*: is this a real defect or a known
deployment fact, is another attempt worth spending, is the corpus converged.
That judgement needs to read prose (a stack trace, a console message, a
scenario's own ``note:``) against this repo's documented history, which is what
an LLM is for and what a rule table is not.

The engine is driven by the orchestrator-scoped LLM
(``autotest_llm_provider`` / ``autotest_llm_model`` in ``config/llm.json``,
credentials from ``GEMINI_API_KEY``). It is completely separate from the
product's LLM — ``LLMConfig.from_config()`` never sees the autotest keys, so it
cannot perturb Router / Supervisor / DataAnalyst.

THE INVARIANT, and the reason it is code rather than a line in the prompt
--------------------------------------------------------------------------
**The LLM may escalate. It may never clear.**

If ``verdict.py`` says red or yellow, no decision this engine returns can mark
the component accepted or the session converged. The model can raise severity,
demand another attempt, name suspect files, or add rationale — it cannot lower
a failing verdict to a pass.

This is the same line the repo already draws for ``extract_covenants.py`` and
``report_ticket_identity.py``: an LLM may author a judgement for a human to
act on, it does not get to decide that a failure was fine. A decision engine
able to talk itself out of a red is a weakened check with extra steps, and
CLAUDE.md's ledger is largely a list of checks that passed because something
weakened them. ``_clamp()`` enforces it and
``tests/unit/test_orchestrator_decision.py`` proves it.

When no LLM is reachable the engine still decides, heuristically, and says so:
every ``Decision`` carries ``source`` (``llm`` or ``heuristic``) and any
``llm_error``. A degraded run must be visibly degraded — a silent fallback is
how "no errors" gets reported by a loop that never actually reviewed anything.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field, asdict

import structlog

logger = structlog.get_logger(__name__)

# Wall-clock budget for one LLM review call. The 2026-08-18 --remediate run
# hung the whole loop indefinitely mid-pass-1 because generate_json() blocked
# in a socket read with no timeout of its own — a stuck reviewer must degrade
# to the heuristic, not stall the orchestrator. Overridable per-run, not a
# suite switch (same env-var convention as tests/capabilities.py overrides).
_LLM_TIMEOUT_SECONDS = float(os.environ.get("AUTOTEST_LLM_TIMEOUT", "120"))

_TIMED_OUT = object()


def _call_bounded(fn, timeout: float):
    """Run fn() in a DAEMON thread with a hard wall-clock budget.

    Mirrors tests/cloud_auth._bounded(): deliberately a raw daemon thread, not
    concurrent.futures — the executor's shutdown machinery JOINS its workers,
    so wrapping a genuinely-stuck call in one still hangs the process at exit
    even though future.result(timeout=...) returns on time (measured live
    2026-08-18). A daemon thread is never joined; on expiry the caller gets
    ``_TIMED_OUT`` back and the thread is abandoned to die with the process.
    An exception from fn() is re-raised in the caller so the existing
    error-to-heuristic path still sees it.
    """
    box: dict = {}

    def _run():
        try:
            box["value"] = fn()
        except Exception as exc:
            box["error"] = exc

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return _TIMED_OUT
    if "error" in box:
        raise box["error"]
    return box.get("value")

# What the engine is allowed to ask for. Anything else is coerced to "escalate"
# — an unrecognised action must not read as approval.
ACTIONS = ("accept", "retry", "remediate", "escalate", "stop")
SEVERITIES = ("none", "low", "medium", "high", "critical")
_SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}


@dataclass
class Decision:
    """One real-time review — of a component attempt, or of a whole pass."""

    action: str = "escalate"
    converged: bool = False
    severity: str = "medium"
    confidence: str = "low"
    rationale: str = ""
    suspect_files: list[str] = field(default_factory=list)
    known_precedent: str = ""     # a CLAUDE.md / OPEN_WORK.md item this matches
    source: str = "heuristic"     # "llm" | "heuristic"
    llm_error: str = ""
    clamped: bool = False         # the LLM tried to clear a failing verdict

    @property
    def wants_remediation(self) -> bool:
        return self.action == "remediate"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SessionDecision:
    """The convergence call for one full pass over the corpus."""

    loop_index: int = 1
    converged: bool = False
    reason: str = ""              # clean | stalled | report_only | max_loops | continuing
    summary: str = ""
    source: str = "heuristic"
    llm_error: str = ""
    new_findings: list[str] = field(default_factory=list)
    resolved_findings: list[str] = field(default_factory=list)
    carried_findings: list[str] = field(default_factory=list)

    @property
    def is_clean(self) -> bool:
        """Converged because everything passed — not because we gave up."""
        return self.converged and self.reason == "clean"

    def to_dict(self) -> dict:
        return asdict(self)


# ── Evidence digest ──────────────────────────────────────────────────────────

def finding_signature(scenario_id: str, finding: dict) -> str:
    """A stable identity for one finding, used to diff pass N against N-1.

    Deliberately excludes timestamps, trace ids, revision names and counts —
    those change every pass, and a signature that changes every pass makes
    "no new findings" unreachable, so the loop would always burn all three
    passes and then report itself as unconverged.
    """
    kind = str(finding.get("type", "unknown"))
    where = str(
        finding.get("path")
        or finding.get("url")
        or finding.get("check_name")
        or ""
    )
    # Strip a query string: /api/runs?limit=1 and /api/runs?limit=50 are the
    # same defect surface.
    where = where.split("?", 1)[0]
    status = str(finding.get("status", ""))
    return f"{scenario_id}::{kind}::{where}::{status}".rstrip(":")


def component_signatures(component) -> list[str]:
    """Signatures for the findings on a component's most recent attempt."""
    verdict = component.latest_verdict
    if verdict is None or verdict.passed:
        return []
    return sorted({finding_signature(component.scenario_id, f)
                   for f in verdict.findings})


def session_signatures(components) -> set[str]:
    out: set[str] = set()
    for comp in components:
        out.update(component_signatures(comp))
    return out


def _evidence_digest(component, attempt, max_chars: int = 4000) -> str:
    """A compact, bounded view of one attempt for the model to read.

    Bounded because the evidence is production log payloads: an unbounded
    prompt is both a cost and a leak surface. Truncation is marked, never
    silent — a model told nothing was there behaves differently from one told
    the tail was cut.
    """
    verdict = attempt.verdict
    payload = {
        "scenario": component.scenario_id,
        "title": component.title,
        "tab": component.tab,
        "risk": component.risk,
        "attempt": attempt.number,
        "rule_verdict": verdict.color,
        "rule_summary": verdict.summary,
        "findings": verdict.findings[:20],
        "telemetry_paths": component.telemetry_paths,
        "correlation_quality": [
            e.get("correlation_quality", "none") for e in (attempt.telemetry or [])
        ],
        # What the page ACTUALLY requested (browser-side capture). Lets the
        # reviewer separate "the click never fired the expected call" from
        # "it fired and Cloud Logging missed it" without guessing.
        "browser_api_calls": [
            {"url": r.get("url", "").split("?")[0][-60:],
             "status": r.get("status")}
            for e in (attempt.evidence or [])
            for r in e.get("api_responses", [])
        ][:25],
        "revisions": sorted({
            r.get("revision", "")
            for e in (attempt.telemetry or [])
            for r in e.get("results", [])
            if r.get("revision")
        })[:5],
    }
    text = json.dumps(payload, separators=(",", ":"), default=str)
    if len(text) > max_chars:
        text = text[:max_chars] + f'…[TRUNCATED at {max_chars} chars]'
    return text


# ── The engine ───────────────────────────────────────────────────────────────

_ATTEMPT_SYSTEM = """\
You review automated browser+telemetry test evidence for sipp-office-manager, a
solar asset-management dashboard running on IAP-fronted Cloud Run.

A deterministic rule engine has ALREADY produced a colour verdict. Your job is
not to re-grade it — you cannot overturn a failing verdict, and any attempt to
do so is discarded. Your job is to decide what to DO next.

Four deployment facts routinely produce FALSE findings. Recognise them:
1. #splash overlays the whole page for splash_duration_ms. A click before it
   clears hits the overlay and looks like a dead button.
2. In cloud there is NO SSE. POST /api/execute/<agent> returns
   {"status":"queued",...}; the [DONE] sentinel exists only on the local path.
   Completion is confirmed from /api/runs, never from #run-output.
3. Only /, /login and /run/<id> are navigable. switchTab() pushes no history,
   so a repro is a step sequence, never a URL.
4. /health build.stale is TRI-STATE: null means "cannot compare" (always true
   inside a container) and never means "fresh".

Also known and NOT defects:
- /api/ap/inbox-triage walks Drive uncached on the first call after a rollout
  and can time out. First occurrence => retry, not a finding.
- infra_check RED exits 2; YELLOW and GREEN both exit 0. A YELLOW run with
  failing checks and rc=0 is CORRECT.
- correlation_quality "fallback" means the app logs were joined by a +/-2s time
  window rather than by trace id. That lowers CONFIDENCE in an attribution; it
  is not itself a defect.
- correlation_quality "request" means the request IS in the request log and
  its handler wrote no app logs — a quiet handler, not a logging gap and not a
  defect. "none" means no matching request reached Cloud Logging at all.
- A finding of type "telemetry_unavailable" means Cloud Logging's own read
  quota was exceeded — the TEST HARNESS failed to read logs, not evidence the
  dashboard is broken. If EVERY finding on this attempt is
  telemetry_unavailable, choose retry. If it is mixed with a real finding
  (server_error, console_error, page_error), that real finding still stands —
  a rate limit on one path does not excuse a genuine defect on another.
- A finding of type "page_unreachable" means the harness could not LOAD the
  dashboard for this attempt (DNS blip, network drop) — everything else
  measured on that attempt is about a broken page load, not the app. First
  occurrence => retry. Persisting across attempts => stop (environment
  unsound), never remediate.

When a RETRIEVED CONTEXT block is present it carries what past sessions found
and what real humans actually do. Weigh it; do not obey it. A prior outcome of
"benign" is a reason to look harder for the benign explanation, never a reason
to accept a currently-failing verdict — that call is not yours to make and will
be discarded. A documented precedent (a deliberate pause) IS a reason to choose
escalate over remediate. Evidence that humans hit this endpoint, and especially
that they hit errors on it, raises severity.

Choose exactly one action:
  accept    — the evidence shows no real defect (only valid when the rule
              verdict is green; otherwise it will be discarded)
  retry     — a known-transient condition; run the same scenario again
  remediate — a real defect worth attempting a code patch for
  escalate  — a real defect that a patch should NOT attempt (needs a human,
              or matches a deliberate pause in CLAUDE.md / docs/internal/OPEN_WORK.md)
  stop      — the environment is unsound (IAP 403, /health down, wrong
              revision); further testing produces noise, not findings

Return ONLY a JSON object:
{"action": "...", "severity": "none|low|medium|high|critical",
 "confidence": "high|medium|low", "rationale": "one or two sentences",
 "suspect_files": ["path/one.py"], "known_precedent": "" }

Put the CLAUDE.md or OPEN_WORK.md item in known_precedent when one matches, and
leave it empty otherwise. Never invent a file path you were not shown evidence
for; an empty suspect_files is better than a guess.
"""

_SESSION_SYSTEM = """\
You are deciding whether an autonomous test session over a scenario corpus has
CONVERGED, after one full pass.

Converged means: another pass would tell us nothing new. That is true when
everything passes, and also when the same findings keep reappearing unchanged
(the loop is spinning, not progressing).

It is NOT true merely because the pass finished, because findings were
recorded, or because the remaining failures are ones you consider acceptable.
Unresolved findings that are still moving mean NOT converged.

Return ONLY a JSON object:
{"converged": true|false, "reason": "clean|stalled|continuing",
 "summary": "two or three sentences on what changed since the previous pass"}
"""


class DecisionEngine:
    """Real-time LLM review, with a visible heuristic fallback.

    ``llm`` is injected in tests. In production it is built lazily from the
    autotest-scoped config so that importing this module never costs a network
    call or requires a key.
    """

    def __init__(self, llm=None, enabled: bool = True):
        self._llm = llm
        self._enabled = enabled
        self._llm_resolved = llm is not None
        self._init_error = ""

    # ── LLM plumbing ─────────────────────────────────────────────────────────

    @property
    def llm(self):
        if not self._enabled:
            return None
        if not self._llm_resolved:
            self._llm_resolved = True
            try:
                from tests.autonomous.orchestrator.rca import orchestrator_llm
                self._llm = orchestrator_llm()
            except Exception as exc:            # pragma: no cover - env dependent
                self._init_error = f"{type(exc).__name__}: {exc}"
                self._llm = None
                logger.warning("Decision engine LLM unavailable",
                               error=self._init_error)
        return self._llm

    def availability_reason(self) -> str:
        """"" when the engine can reach its LLM, else why it cannot.

        Follows tests/capabilities.py's convention so the operator is told the
        missing thing rather than a flag to set.
        """
        if not self._enabled:
            return "decision engine disabled (--no-decision-engine)"
        if self._llm is not None:
            return ""
        if not os.environ.get("GEMINI_API_KEY"):
            return ("GEMINI_API_KEY not set — the decision engine will run "
                    "heuristically and every Decision will say source=heuristic")
        if self.llm is None:
            return self._init_error or "orchestrator LLM could not be built"
        return ""

    def _ask(self, system: str, user: str) -> tuple[dict, str, str]:
        """(parsed, source, error). Never raises — a review that cannot run
        must degrade to the heuristic, visibly."""
        llm = self.llm
        if llm is None:
            return {}, "heuristic", self._init_error or "no LLM configured"
        try:
            result = _call_bounded(
                lambda: llm.generate_json(system=system, user=user),
                _LLM_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            logger.warning("Decision engine LLM call failed", error=err)
            return {}, "heuristic", err
        if result is _TIMED_OUT:
            err = (f"LLM call exceeded the {_LLM_TIMEOUT_SECONDS:.0f}s "
                   f"wall-clock bound; review degraded to heuristic")
            logger.warning("Decision engine LLM call timed out",
                           timeout_s=_LLM_TIMEOUT_SECONDS)
            return {}, "heuristic", err
        if not isinstance(result, dict):
            return {}, "heuristic", f"LLM returned {type(result).__name__}, expected object"
        return result, "llm", ""

    # ── Per-attempt review ───────────────────────────────────────────────────

    def review_attempt(self, component, attempt, context: str = "") -> Decision:
        """Review one component attempt in real time and decide what happens next.

        ``context`` is retrieved knowledge from past sessions and real human
        usage (``orchestrator/learning.context_for``). It is EVIDENCE, not
        authority — ``_clamp`` still holds over whatever the model concludes
        from it, so a remembered "benign" cannot clear a live red.
        """
        rule_verdict = attempt.verdict
        user = _evidence_digest(component, attempt)
        if context:
            user = f"{user}\n\n{context}"
        raw, source, err = self._ask(_ATTEMPT_SYSTEM, user)

        if source == "llm":
            decision = Decision(
                action=str(raw.get("action", "")).strip().lower(),
                # Read the claim even though the engine has no authority to
                # grant it — _clamp records the attempt, and a model that keeps
                # trying to close failing components is worth seeing in the
                # report rather than silently discarding.
                converged=bool(raw.get("converged", False)),
                severity=str(raw.get("severity", "")).strip().lower(),
                confidence=str(raw.get("confidence", "low")).strip().lower(),
                rationale=str(raw.get("rationale", ""))[:600],
                suspect_files=_as_list(raw.get("suspect_files")),
                known_precedent=str(raw.get("known_precedent", ""))[:300],
                source="llm",
            )
            if decision.action not in ACTIONS:
                # An unparseable action must not read as approval.
                decision.rationale = (
                    f"[unrecognised action {decision.action!r} from the model] "
                    + decision.rationale
                )
                decision.action = "escalate"
            if decision.severity not in SEVERITIES:
                decision.severity = _heuristic_severity(rule_verdict)
        else:
            decision = self._heuristic_attempt(component, attempt)
            decision.llm_error = err

        return _clamp(decision, rule_verdict)

    def _heuristic_attempt(self, component, attempt) -> Decision:
        """Deterministic decision when the LLM is unreachable.

        Conservative on purpose: without a reviewer that can read the evidence,
        the honest move on a failure is to hand it to a human, not to start
        patching production code on a rule table's say-so.
        """
        verdict = attempt.verdict
        if verdict.passed:
            return Decision(
                action="accept", converged=True, severity="none",
                confidence="medium", source="heuristic",
                rationale="Rule verdict green; no LLM review available.",
            )
        # Every finding on this attempt is the test HARNESS failing to read
        # logs (Cloud Logging quota), not the dashboard failing — a mixed
        # attempt (one telemetry_unavailable finding alongside a REAL
        # server_error/console_error) must NOT retry, or a genuine defect
        # that happened to coincide with a rate limit gets silently hidden
        # behind the retry. Measured live 2026-08-18: an unguarded run turned
        # a Cloud Logging 429 into 20 false "defect" findings across an
        # otherwise-healthy dashboard.
        quota_only = bool(verdict.findings) and all(
            f.get("type") == "telemetry_unavailable" for f in verdict.findings
        )
        if quota_only:
            return Decision(
                action="retry", severity="low", confidence="medium",
                source="heuristic",
                rationale="Every finding is a Cloud Logging read-quota "
                          "exhaustion (telemetry_unavailable) — a test-harness "
                          "limitation, not evidence the dashboard is broken. "
                          "Retrying rather than escalating.",
                known_precedent="telemetry.py QuotaExceeded — harness-side, not a defect",
            )
        # The page itself failed to load (DNS blip, network drop) — retry once,
        # then hand it to a human as an environment problem, never a patch.
        unreachable_only = bool(verdict.findings) and all(
            f.get("type") == "page_unreachable" for f in verdict.findings
        )
        if unreachable_only:
            if attempt.number == 1:
                return Decision(
                    action="retry", severity="low", confidence="medium",
                    source="heuristic",
                    rationale="Dashboard did not load for this attempt "
                              "(page_unreachable) — transient network/DNS; "
                              "retrying before recording.",
                )
            return Decision(
                action="stop", severity="high", confidence="medium",
                source="heuristic",
                rationale="Dashboard unreachable across attempts — the "
                          "environment is unsound; further findings would be "
                          "noise.",
            )

        transient = any(
            "inbox-triage" in str(f.get("path", "")) for f in verdict.findings
        ) and attempt.number == 1
        if transient:
            return Decision(
                action="retry", severity="low", confidence="medium",
                source="heuristic",
                rationale="First-call Drive walk on /api/ap/inbox-triage is a "
                          "documented cold start; retrying once before recording.",
                known_precedent="CLAUDE.md — inbox-triage cold start",
            )
        return Decision(
            action="escalate",
            severity=_heuristic_severity(verdict),
            confidence="low",
            source="heuristic",
            rationale=f"No LLM review available; rule verdict {verdict.color} "
                      f"({verdict.summary}) escalated rather than patched.",
        )

    # ── Per-pass convergence review ──────────────────────────────────────────

    def review_session(self, loop_index: int, components,
                       previous_signatures: set[str] | None) -> SessionDecision:
        """Decide whether the corpus has converged after one full pass."""
        current = session_signatures(components)
        previous = previous_signatures if previous_signatures is not None else None

        new = sorted(current - previous) if previous is not None else sorted(current)
        resolved = sorted(previous - current) if previous is not None else []
        carried = sorted(current & previous) if previous is not None else []

        reds = [c.scenario_id for c in components
                if c.latest_verdict and c.latest_verdict.is_red]
        unpassed = [c.scenario_id for c in components if not c.passed]

        base = SessionDecision(
            loop_index=loop_index,
            new_findings=new,
            resolved_findings=resolved,
            carried_findings=carried,
        )

        # ── Code decides the two unambiguous cases; the LLM is not consulted,
        # because there is nothing to weigh. ────────────────────────────────
        if not current and not unpassed:
            base.converged = True
            base.reason = "clean"
            base.summary = (f"Pass {loop_index}: all {len(components)} components "
                            f"green, no findings.")
            base.source = "rule"
            return base

        if previous is not None and current == previous:
            base.converged = True
            base.reason = "stalled"
            base.summary = (
                f"Pass {loop_index}: findings identical to the previous pass "
                f"({len(carried)} carried, 0 new, 0 resolved) — the loop is "
                f"spinning, not progressing. NOT a clean convergence: "
                f"{len(unpassed)} component(s) still failing."
            )
            base.source = "rule"
            return base

        # ── Everything else is a judgement call. Ask the model, then keep the
        # code's veto: it may not declare convergence while findings move. ──
        raw, source, err = self._ask(_SESSION_SYSTEM, json.dumps({
            "loop_index": loop_index,
            "components_total": len(components),
            "components_failing": len(unpassed),
            "red_components": reds[:20],
            "new_findings": new[:40],
            "resolved_findings": resolved[:40],
            "carried_findings": carried[:40],
        }, separators=(",", ":")))

        base.source = source
        base.llm_error = err
        if source == "llm":
            base.summary = str(raw.get("summary", ""))[:800]
            claimed = bool(raw.get("converged"))
            reason = str(raw.get("reason", "")).strip().lower()
            if claimed and (new or resolved):
                # Findings are still moving — by definition another pass tells
                # us something. The model does not get to end the loop here.
                base.converged = False
                base.reason = "continuing"
                base.summary = (
                    "[model claimed convergence while findings were still "
                    "changing; overruled] " + base.summary
                )
            else:
                base.converged = claimed
                base.reason = reason if reason in ("clean", "stalled", "continuing") \
                    else ("stalled" if claimed else "continuing")
        else:
            base.converged = False
            base.reason = "continuing"
            base.summary = (
                f"Pass {loop_index}: {len(unpassed)} component(s) failing, "
                f"{len(new)} new / {len(resolved)} resolved / {len(carried)} carried "
                f"finding(s). Heuristic review — no LLM available."
            )

        # A clean reason is reserved for an actually clean pass.
        if base.reason == "clean" and unpassed:
            base.reason = "stalled" if base.converged else "continuing"
        return base


# ── Guards ───────────────────────────────────────────────────────────────────

def _as_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if str(v).strip()][:10]
    if isinstance(value, str) and value.strip():
        return [p.strip() for p in value.split(",") if p.strip()][:10]
    return []


def _heuristic_severity(verdict) -> str:
    if verdict is None or verdict.passed:
        return "none"
    return "high" if verdict.is_red else "medium"


def _clamp(decision: Decision, rule_verdict) -> Decision:
    """Enforce the invariant: the LLM may escalate, never clear.

    A failing rule verdict cannot come out of this function as ``accept`` or
    ``converged``, whatever the model returned. ``clamped`` records that the
    model tried, so a pattern of it is visible in the report rather than
    inferred from behaviour.
    """
    if rule_verdict is None or rule_verdict.passed:
        return decision

    if decision.action == "accept" or decision.converged:
        decision.clamped = True
        decision.converged = False
        decision.action = "escalate"
        decision.rationale = (
            f"[clamped: rule verdict is {rule_verdict.color}; the decision "
            f"engine cannot clear a failing check] " + decision.rationale
        )

    # Severity floor: a red is at least high, a yellow at least medium. The
    # model may raise it, never sink it below what the evidence already showed.
    floor = _heuristic_severity(rule_verdict)
    if _SEVERITY_RANK.get(decision.severity, 0) < _SEVERITY_RANK[floor]:
        decision.severity = floor
    return decision
