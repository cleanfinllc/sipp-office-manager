"""infra_check's exit code is a contract, and it is stated in its own output.

Run #1011 recorded `status=failure`, `risk_level=high` on `returncode=0`
(OPEN_WORK item 9). The log checker found nothing — `key_findings` is empty. The
verdict was the reviewing LLM's, and its full reasoning was:

    "the 'Return code: 0' is misleading. A health check with failures or
     warnings should typically return a non-zero exit code to properly signal a
     non-fully successful operation to automation systems."

It was applying a general convention because nothing in the output said what
this agent's convention is. Runs #1014 and #1026 emitted the same shape and were
approved, which is what made it read as transient rather than as a gap.

Two things follow, and both are pinned here: RED must actually exit non-zero,
and YELLOW's deliberate zero must be *stated* where the reviewer reads it.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py"


@pytest.fixture(scope="module")
def infra():
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("_run_infra_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_run_infra_check"] = mod
    spec.loader.exec_module(mod)
    return mod


def _r(name, status):
    return {"check_name": name, "display_name": name, "status": status}


# ── The exit code follows severity ──────────────────────────────────────────

def test_all_passing_is_green_and_exits_zero(infra):
    results = [_r("gemini_api", "pass"), _r("eia_api", "pass")]
    assert infra.overall_status(results) == "green"
    assert infra.EXIT_CODE["green"] == 0


def test_a_non_critical_failure_is_yellow_and_still_exits_zero(infra):
    """The behaviour #1011 objected to — kept, and now justified in the output.
    A rate API being down is news for the panel, not a reason to fail the agent
    and block everything downstream of it via Supervisor.can_proceed."""
    results = [_r("gemini_api", "pass"), _r("eia_api", "fail"), _r("plaid_api", "warn")]
    assert infra.overall_status(results) == "yellow"
    assert infra.EXIT_CODE["yellow"] == 0


def test_a_critical_failure_is_red_and_exits_non_zero(infra):
    """This is what #1011 was reaching for and could not get: a health check
    that signals a real outage to whatever ran it."""
    results = [_r("cloud_sql_om", "fail"), _r("eia_api", "pass")]
    assert infra.overall_status(results) == "red"
    assert infra.EXIT_CODE["red"] != 0


# ── The convention is stated where the reviewer reads it ────────────────────

def test_yellow_output_says_the_zero_exit_is_deliberate(infra):
    note = infra._EXIT_NOTE["yellow"]
    assert "BY DESIGN" in note
    assert "0" in note
    assert "not a failed one" in note, (
        "the reviewing LLM only sees stdout — an unexplained rc=0 next to "
        "'2 failing' is what produced #1011's failure verdict"
    )


def test_red_output_explains_the_non_zero_exit(infra):
    assert "Exit code 2" in infra._EXIT_NOTE["red"]
    assert "CRITICAL" in infra._EXIT_NOTE["red"]


def test_the_exit_code_actually_reaches_the_shell():
    """main() returning an int is not an exit code — the entrypoint has to pass
    it to sys.exit, or RED silently exits 0 again."""
    src = SCRIPT.read_text()
    assert "sys.exit(main())" in src


def test_failing_checks_are_named_not_just_counted():
    """'2 failing' with no names leaves the reviewer — and the human — nothing
    to act on."""
    src = SCRIPT.read_text()
    assert "Failing checks: " in src
    assert "[CRITICAL]" in src


# ── One definition of "critical" ────────────────────────────────────────────

def test_the_agent_and_the_dashboard_read_the_same_critical_set(infra):
    """They each kept a copy and the copies had drifted: the dashboard's omitted
    cloud_sql_finance, dashboard_local and all five schema_* checks, so a run
    the agent graded RED painted the Infra panel YELLOW — false comfort, exactly
    the failure mode this repo keeps producing."""
    from core.infra_checks import CRITICAL_CHECKS

    assert infra.CRITICAL is CRITICAL_CHECKS

    ops = (ROOT / "dashboard" / "blueprints" / "ops.py").read_text()
    assert "infra_overall_status" in ops
    assert 'CRITICAL = {"gemini_api"' not in ops, "the drifted copy is back"


def test_the_shared_grader_agrees_with_the_agents(infra):
    from core.infra_checks import overall_status

    results = [_r("schema_om", "fail"), _r("eia_api", "pass")]
    statuses = {r["check_name"]: r["status"] for r in results}
    assert overall_status(statuses) == infra.overall_status(results) == "red"


def test_every_critical_name_is_a_real_check(infra):
    """A typo in the set is invisible: the name simply never matches, and the
    check silently stops being critical."""
    from core.infra_checks import CRITICAL_CHECKS

    declared = {c[0] for c in infra.CHECKS}
    assert CRITICAL_CHECKS <= declared, CRITICAL_CHECKS - declared
