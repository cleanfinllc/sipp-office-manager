"""A failed AP step must fail the PROCESS, not just appear in a summary string.

`run-ap-checker.py` wraps each pipeline step in its own try/except that records
`step_results["1 (Fetch)"] = f"FAILED: {exc}"` and lets the run continue, so a
later step still gets its turn. That part is deliberate. What was missing is the
other half: `main()` had no `sys.exit`, so the process exited 0 whatever
happened. A Gmail auth failure therefore reported success — the supervisor
reviewed a report with data silently absent, the Cloud Run execution counted as
succeeded so `max_retries` could never retry it, and the AP Tools "Fetch from
email" button would have shown a green tick over a fetch that pulled nothing.

Same family as `tests/unit/test_cli_exit_code_propagation.py`: assert on the
process and on the mapping, never on a constant that agrees with itself.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"
SCRIPT = SCRIPTS / "run-ap-checker.py"
SRC = SCRIPT.read_text()


@pytest.fixture(scope="module")
def wrapper():
    """Import the hyphenated script by path (its own bootstrap needs scripts/)."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("run_ap_checker_under_test", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(SCRIPTS))


class TestExitCodeMapping:
    def test_all_steps_ok_is_zero(self, wrapper):
        assert wrapper._exit_code({
            "1 (Fetch)": "3 new invoice(s) fetched",
            "2 (Parse)": "3 invoice(s) parsed",
            "4 (Closeout)": "0 invoice(s) filed",
        }) == 0

    def test_a_failed_step_is_nonzero(self, wrapper):
        """The case the whole fix exists for: Gmail unreachable."""
        assert wrapper._exit_code({
            "1 (Fetch)": "FAILED: gmail_auth=service_account but no key found",
            "2 (Parse)": "0 invoice(s) parsed",
        }) == 1

    def test_a_later_step_failing_is_also_nonzero(self, wrapper):
        assert wrapper._exit_code({
            "1 (Fetch)": "3 new invoice(s) fetched",
            "4 (Closeout)": "FAILED: boom",
        }) == 1

    def test_no_steps_ran_is_zero(self, wrapper):
        """A utility invocation (--status) records nothing and is not a failure."""
        assert wrapper._exit_code({}) == 0

    def test_failed_step_names_reports_every_failure(self, wrapper):
        names = wrapper.failed_step_names({
            "1 (Fetch)": "FAILED: a",
            "2 (Parse)": "ok",
            "4 (Closeout)": "FAILED: b",
        })
        assert sorted(names) == ["1 (Fetch)", "4 (Closeout)"]

    def test_a_zero_count_is_not_a_failure(self, wrapper):
        """"0 new invoice(s) fetched" is the ordinary quiet case, not an error.

        Guards against a future mapping that keys on a count instead of on the
        FAILED sentinel the except branches actually write.
        """
        assert wrapper._exit_code({"1 (Fetch)": "0 new invoice(s) fetched"}) == 0


class TestProcessPropagation:
    def test_main_result_reaches_sys_exit(self):
        """`main()` returning an rc is worthless if __main__ discards it.

        This is exactly how the infra_check defect survived: the constant was
        right and the process exit was wrong.
        """
        assert "sys.exit(main())" in SRC, (
            "run-ap-checker.py must exit with main()'s return code — a bare "
            "main() call makes every run exit 0 regardless of the outcome"
        )

    def test_main_returns_the_computed_code(self):
        assert "rc = _exit_code(step_results)" in SRC and "return rc" in SRC, (
            "main() must return _exit_code(step_results)"
        )

    def test_a_broken_invocation_actually_exits_nonzero(self):
        """End-to-end control: the process really can report failure.

        argparse rejects an unknown flag with exit 2. If this ever returns 0 the
        interpreter is swallowing exits and every assertion above is moot.
        """
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--definitely-not-a-flag"],
            capture_output=True, text=True, timeout=120, cwd=str(SCRIPTS),
        )
        assert result.returncode != 0
