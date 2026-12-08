"""exit_contract.py — Every agent's exit code is a typed contract.

The prompt's Rule 2: ``rc != 0`` does not mean failure in this codebase.
``infra_check`` YELLOW exits 0 by design; ``meter_trueup`` exits 2 only when
*every* fetch failed; ``ppa_invoicing`` encodes *which step* aborted as 2 vs 3;
reaped orphan runs are -1. An orchestrator that grades naively will "fix"
correct behaviour. Run #1011 is the recorded precedent — an LLM graded a healthy
run as failure purely because it expected a non-zero code.

This module defines ``ExitContract`` — the typed review that converts ``returncode``
+ ``stdout``/``stderr`` into a colour verdict the orchestrator can act on, and
``review_color()`` that wraps the LLM-based review used by the supervisor.

Every agent declares its contract in ``AGENT_EXIT_CONTRACTS``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict


# ── ExitContract: typed exit-code contract per agent ────────────────────────


@dataclass(frozen=True)
class ExitContract:
    """The exit-code contract for one agent.

    ``codes`` maps each legal returncode to a canonical meaning.
    ``colour`` is the orchestrator-facing verdict the code represents.
    """

    agent_key: str
    codes: Dict[int, str] = field(default_factory=lambda: {0: "success"})
    colour_map: Dict[int, str] = field(default_factory=lambda: {0: "green"})

    def meaning(self, returncode: int) -> str:
        return self.codes.get(
            returncode,
            f"unknown exit code {returncode}",
        )

    def colour(self, returncode: int) -> str:
        return self.colour_map.get(returncode, "red")

    def is_success(self, returncode: int) -> bool:
        return self.colour(returncode) == "green"


# ── The contract registry ──────────────────────────────────────────────────
#
# This is the SINGLE source of truth for what every agent's exit codes mean.
# Adding a new agent means adding an entry here AND a test in
# tests/unit/test_exit_contract.py.
#
# Rule 2 in practice:
#   - infra_check YELLOW (rc=0): exit 0 BY DESIGN — stated in its own output
#   - meter_trueup rc=2: only when EVERY fetch failed; partial failures rc=0
#   - ppa_invoicing rc=2: step 2 (email) aborted; rc=3: step 3 (drive) aborted
#   - reaped orphan: rc=-1 (system signal / container kill)

AGENT_EXIT_CONTRACTS: Dict[str, ExitContract] = {
    "om_case_agent": ExitContract(
        agent_key="om_case_agent",
        codes={
            0: "ran; every case that could be read was decided (or skipped as already run)",
            1: "crashed",
            2: "yellow — ran but DEGRADED: LLM unavailable for a case, mail cursor unreachable, "
               "a thread unreachable for a case that has one, or an execution failed",
        },
        colour_map={0: "green", 1: "red", 2: "yellow"},
    ),
    "infra_check": ExitContract(
        agent_key="infra_check",
        codes={
            0: "green (all passing) or yellow (non-critical failure — BY DESIGN exits 0)",
            1: "crashed",
            2: "red — critical check(s) failed (what the script actually exits)",
        },
        colour_map={0: "green", 1: "red", 2: "red"},
    ),
    "meter_trueup": ExitContract(
        agent_key="meter_trueup",
        codes={
            0: "all fetches succeeded (partial success included)",
            2: "every fetch failed — no data retrieved at all",
        },
        colour_map={0: "green", 2: "red"},
    ),
    "ppa_invoicing": ExitContract(
        agent_key="ppa_invoicing",
        codes={
            0: "all steps completed",
            2: "step 2 (email dispatch) aborted",
            3: "step 3 (drive archive) aborted",
        },
        colour_map={0: "green", 2: "yellow", 3: "yellow"},
    ),
    # Every other agent gets the generic default from contract_for(): 0 is
    # green, 2 is yellow (core/run_health.py D1: the run finished but an input
    # was unreachable or a side effect did not happen) and any other code is
    # red, so Supervisor._clamp_to_exit_code can never store a non-zero exit as
    # success (hardening plan D4). An agent whose 2 means something worse
    # (infra_check RED, meter_trueup "every fetch failed") declares it above.

}

# Known orphan reap code (system-level, not agent-specific)
ORPHAN_REAP_CODE = -1


def contract_for(agent_key: str) -> ExitContract:
    """Look up an agent's exit contract, or return a generic default."""
    return AGENT_EXIT_CONTRACTS.get(
        agent_key,
        ExitContract(
            agent_key=agent_key,
            codes={0: "success", 1: "crashed",
                   2: "degraded — ran, but an input or side effect was incomplete"},
            colour_map={0: "green", 2: "yellow"},
        ),
    )


# argparse also exits 2 ("usage: ... error: unrecognized arguments"). That is a
# run that never started, not a degraded one, and must not borrow D1's yellow.
_ARGPARSE_ERROR = __import__("re").compile(
    r"^usage: .*?^\S*: error: ", __import__("re").M | __import__("re").S)


def is_usage_error(returncode: int, stdout: str = "", stderr: str = "") -> bool:
    return returncode == 2 and bool(
        _ARGPARSE_ERROR.search(stderr or "") or _ARGPARSE_ERROR.search(stdout or ""))


# ── review_color — wraps LLM-based supervisor review ────────────────────────


def review_colour(
    returncode: int,
    stdout: str = "",
    stderr: str = "",
    agent_key: str | None = None,
    llm_client=None,
) -> str:
    """Return a verdict colour for a finished run.

    Priority order:
    1. Exit-contract colour (fast, deterministic).
    2. If an LLM client is provided and the contract colour is not green,
       optionally invoke LLM review (reserved for supervisor integration).
    3. Fallback: contract colour.

    The exit-contract is always the source of truth for known agents;
    LLM review is advisory and only consulted when explicitly requested.
    """
    ec = contract_for(agent_key or "unknown")
    verdict = ec.colour(returncode)

    # If contract says green, that's final — no LLM needed
    if verdict == "green":
        return "green"

    # LLM overlay only if provided and the agent has no explicit colour for this code
    if llm_client and returncode not in ec.colour_map:
        try:
            from core.llm_client import LLMClient
            from core.prompts import render

            if isinstance(llm_client, LLMClient):
                prompt = render(
                    "exit_review",
                    agent_key=agent_key or "unknown",
                    returncode=str(returncode),
                    codes=str(ec.codes),
                    stdout_tail=stdout[-1000:] if stdout else "(empty)",
                    stderr_tail=stderr[-500:] if stderr else "(empty)",
                )
                result = llm_client._call_text(system=prompt,
                                               user=render("exit_review_user"))
                if result and result.strip().lower() in ("green", "yellow", "red"):
                    verdict = result.strip().lower()
        except Exception:
            pass  # If LLM review fails, stick with contract colour

    return verdict