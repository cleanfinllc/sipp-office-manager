"""RunHealth — one place that decides whether a run was complete.

Agents used to print "(!)" and exit 0 whenever an input was unreachable or a
side effect failed, so the run looked healthy to the scheduler and to the
reviewing LLM. Measured examples (AGENT_HARDENING_PLAN.md): step 1 of the O&M
pipeline exiting 0 with monitoring blind, ``entity_calendar`` stamping a
deadline "reminded" when no email left, ``meter_trueup`` reporting
``failed=0`` after every fetch 401'd.

Convention (design decision D1):

====  =================================================================
Exit  Meaning
====  =================================================================
0     ran, and its inputs were complete
2     ran, but DEGRADED: an input was unreachable or empty when it must
      not be, or a required side effect did not happen
1     crashed (an uncaught exception; Python's own default)
====  =================================================================

stdout is all the reviewing LLM sees, so :meth:`RunHealth.print_summary`
prints the convention itself (same reason ``infra_check`` does).
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import TextIO

EXIT_OK = 0
EXIT_DEGRADED = 2

#: A run that found NOTHING to do prints a line starting with this and exits 0.
#: ``core.supervisor`` then records it without an LLM review — but only for an
#: agent in ``NOOP_AGENTS``, only on exit 0, and only when the log checker found
#: nothing. A 15-minute poll is mostly empty; reviewing each empty run was one
#: model call per poll to say "nothing happened".
NOOP_MARKER = "SIPP_NOOP:"
NOOP_AGENTS = frozenset({"om_case_agent"})


#: An agent that has nothing configured to work on prints this marker and exits
#: 0. The run is recorded as ``not_configured`` (a grey tile), never ``success``:
#: rec_tracker was green for months while its own output said "no incentive
#: entries configured" — it had never tracked anything.
NOT_CONFIGURED_MARKER = "SIPP_NOT_CONFIGURED:"
NOT_CONFIGURED_STATUS = "not_configured"


def not_configured_reason(stdout: str, returncode: int) -> str | None:
    """The reason after NOT_CONFIGURED_MARKER on a clean exit, else None."""
    if returncode != 0:
        return None
    for line in (stdout or "").splitlines():
        if line.startswith(NOT_CONFIGURED_MARKER):
            return line[len(NOT_CONFIGURED_MARKER):].strip() or "nothing configured"
    return None


def is_noop_run(agent_key: str, stdout: str, returncode: int) -> bool:
    """True when ``stdout`` declares the run had nothing to do (see NOOP_MARKER)."""
    if returncode != 0 or agent_key not in NOOP_AGENTS:
        return False
    return any(line.startswith(NOOP_MARKER) for line in (stdout or "").splitlines())


CONVENTION_NOTE = (
    "Exit codes: 0 = inputs complete, 2 = ran but DEGRADED (an input was "
    "unreachable or a required side effect did not happen — review the "
    "reasons above), 1 = crashed. An exit of 2 is a warning to review, not a crash."
)


@dataclass
class RunHealth:
    name: str = ""
    attempted: int = 0
    failed: int = 0
    reasons: list[str] = field(default_factory=list)
    side_effect_failures: list[str] = field(default_factory=list)

    # ── recording ───────────────────────────────────────────────────────
    def attempt(self, n: int = 1) -> None:
        self.attempted += n

    def fail(self, reason: str = "") -> None:
        """One attempted item failed. Counts toward attempted if not already."""
        self.failed += 1
        if self.failed > self.attempted:
            self.attempted = self.failed
        if reason:
            self.reasons.append(str(reason))

    def degraded(self, reason: str) -> None:
        """An input was unreachable, or empty where it must not be."""
        self.reasons.append(str(reason))

    def side_effect_failed(self, reason: str) -> None:
        """A required side effect (email, draft, label, upload) did not happen."""
        self.side_effect_failures.append(str(reason))

    # ── verdict ─────────────────────────────────────────────────────────
    @property
    def all_failed(self) -> bool:
        return self.attempted > 0 and self.failed >= self.attempted

    @property
    def is_degraded(self) -> bool:
        return bool(self.reasons or self.side_effect_failures or self.failed)

    def exit_code(self) -> int:
        return EXIT_DEGRADED if self.is_degraded else EXIT_OK

    # ── output ──────────────────────────────────────────────────────────
    def summary_lines(self) -> list[str]:
        label = f"[{self.name}] " if self.name else ""
        lines = []
        if self.attempted or self.failed:
            lines.append(f"{label}attempted={self.attempted} failed={self.failed}")
        for r in self.reasons:
            lines.append(f"{label}DEGRADED: {r}")
        for r in self.side_effect_failures:
            lines.append(f"{label}SIDE EFFECT FAILED: {r}")
        lines.append(f"{label}RESULT: {'DEGRADED (exit 2)' if self.is_degraded else 'OK (exit 0)'}")
        lines.append(CONVENTION_NOTE)
        return lines

    def print_summary(self, file: TextIO | None = None) -> None:
        out = file or sys.stdout
        for line in self.summary_lines():
            print(line, file=out)
