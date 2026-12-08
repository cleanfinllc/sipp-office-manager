"""Data models for the orchestrator loop.

Component — a scenario (journey) being tested
Attempt   — one execution of a component with its evidence + verdict
Verdict   — the colour (green/yellow/red) and whether it's remediable
Remediation — the patch applied (if any)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids a circular import
    from tests.autonomous.orchestrator.decision import Decision, SessionDecision


@dataclass
class Verdict:
    """Colour-coded verdict for a single component attempt."""

    color: str = "green"  # green | yellow | red
    summary: str = ""
    remediable: bool = True
    findings: list[dict] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.color == "green"

    @property
    def is_red(self) -> bool:
        return self.color == "red"


@dataclass
class Remediation:
    """What was done to fix a failing component."""

    applied: bool = False
    patch_summary: str = ""
    revision: str = ""
    deploy_id: str = ""
    rollback_revision: str = ""  # captured before promote, for rollback
    error: str = ""


@dataclass
class Attempt:
    """One execution of a component, with evidence and verdict."""

    number: int = 0
    verdict: Verdict = field(default_factory=Verdict)
    evidence: list[dict] = field(default_factory=list)
    telemetry: list[dict] = field(default_factory=list)
    remediation: Optional[Remediation] = None
    duration_secs: float = 0.0
    # The decision engine's real-time review of THIS attempt. None only when the
    # attempt was built by hand (fixtures); the loop always populates it.
    decision: Optional["Decision"] = None

    @property
    def needs_remediation(self) -> bool:
        return not self.verdict.passed and self.verdict.remediable


@dataclass
class Component:
    """A scenario/journey the orchestrator exercises."""

    scenario_id: str
    title: str = ""
    risk: str = "read_only"
    tab: str = ""
    telemetry_paths: list[dict] = field(default_factory=list)
    actions: list[dict] = field(default_factory=list)
    cleanup: str = "none"
    # A scenario the operator must NAME to run (--scenario <id>). Set on
    # journeys that mutate production and cannot clean up after themselves, so
    # an unattended convergence run — which re-runs the corpus up to MAX_LOOPS
    # times — cannot leave residue nobody asked for.
    opt_in: bool = False
    attempts: list[Attempt] = field(default_factory=list)
    # Attempts from COMPLETED passes, one list per pass. The outer convergence
    # loop clears `attempts` between passes (otherwise pass 2 starts already at
    # the MAX_LOOP cap and exercises nothing, which reads as "converged" from a
    # loop that never ran) — this keeps the evidence for the report.
    history: list[list[Attempt]] = field(default_factory=list)

    @property
    def latest_verdict(self) -> Optional[Verdict]:
        if self.attempts:
            return self.attempts[-1].verdict
        return None

    @property
    def passed(self) -> bool:
        v = self.latest_verdict
        return v is not None and v.passed

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)

    @property
    def session_id(self) -> str:
        """Session-scoped identifier for ledger entries."""
        return f"orchestrator-{self.scenario_id}"


@dataclass
class LoopRecord:
    """One full pass over the corpus, and the convergence call that ended it."""

    loop_index: int = 1
    decision: Optional["SessionDecision"] = None
    duration_secs: float = 0.0
    passed: int = 0
    total: int = 0
    signatures: list[str] = field(default_factory=list)
    engine_source: str = "heuristic"
    learned_documents: int = 0   # findings written back to the RAG store

    @property
    def converged(self) -> bool:
        return bool(self.decision and self.decision.converged)

    @property
    def is_clean(self) -> bool:
        """Converged BECAUSE everything passed — not because we gave up.

        The distinction is the whole point: `stalled` and `max_loops` are also
        terminal, and neither is a passing run.
        """
        return bool(self.decision and self.decision.is_clean)


@dataclass
class SessionContext:
    """Shared context for the entire orchestrator session."""

    session_id: str
    stack: str
    max_loop: int = 3
    phases: list[int] = field(default_factory=lambda: [0, 2])
    remediate: bool = False
    promote: bool = False
    report_only: bool = True
    stack_url: str = ""
    token: str = ""
    token_expiry: str = ""
    splash_ms: int = 5000
    components: list[Component] = field(default_factory=list)
    max_loops: int = 3          # full-corpus passes (config.MAX_LOOPS)
    decision_engine: bool = True
    # A pre-built image digest/tag to verify on the L2 rung when remediation
    # runs. Empty means "no candidate": the ladder is skipped with a named
    # reason — remediate() never invents an image to deploy.
    candidate_image: str = ""
    # Liveness plumbing (session_log.SessionLog / Heartbeat), attached by
    # __main__ or run_until_convergence. Optional so unit tests and single-pass
    # callers need no setup; every consumer treats None as "not wired".
    session_log: Optional[object] = field(default=None, repr=False)
    heartbeat: Optional[object] = field(default=None, repr=False)

    @property
    def is_live(self) -> bool:
        """True if the session is running against live cloud."""
        return bool(self.stack_url) and not self.stack_url.startswith("http://127.0.0.1")