"""A failing agent must fail the PROCESS, not just the run record.

Found 2026-08-16 by the autonomous production loop. `infra_check` ran in Cloud
Run, correctly computed RED and printed "Exit code 2 — a CRITICAL check is
down", and the Cloud Run execution still reported `succeededCount=1`. The
container `exec`s `office_manager.py run <agent>` (scripts/cloud-entrypoint.sh
step 10), but `cmd_run` returns None and `main()` discards the return value —
so the process always exits 0 no matter what the agent did.

Consequences: every scheduled Cloud Run job reports success regardless of
outcome, `max_retries=1` (infra/gcp/__main__.py) can never retry a real
failure, and any alert keyed on job-execution failure is blind.

`tests/unit/test_infra_check_exit_contract.py` did not catch this: it asserts
`EXIT_CODE["red"] != 0`, a lookup in a dict literal, while its docstring claims
the check "signals a real outage to whatever ran it". The constant was right
and the process exit was wrong — the same shape as the mocked Graph fakes that
only proved the code matched itself. These tests assert on the process.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run_cli(*args: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    import os
    env = dict(os.environ)
    env.setdefault("SIPP_DENY_AGENT_EXEC", "1")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(ROOT / "office_manager.py"), *args],
        capture_output=True, text=True, timeout=300, cwd=str(ROOT), env=env,
    )


def test_deny_guard_exit_code_reaches_the_shell():
    """The one refusal path that already called sys.exit stays non-zero.

    This is the control: it proves the harness can observe a non-zero exit from
    this CLI at all, so a zero from the agent path below is a real defect and
    not a measurement artifact.
    """
    r = _run_cli("run", "infra_check")
    assert r.returncode == 3, (
        f"SIPP_DENY_AGENT_EXEC guard should exit 3, got {r.returncode}\n"
        f"stdout: {r.stdout[-800:]}\nstderr: {r.stderr[-800:]}"
    )


def test_cmd_run_returns_the_agent_returncode(monkeypatch):
    """`cmd_run` must hand the agent's returncode back to `main()`.

    Driven through the real function rather than a subprocess so no agent
    actually executes.
    """
    import types
    import office_manager as om

    class _Result:
        returncode = 2
        stdout = "Exit code 2 — a CRITICAL check is down"
        stderr = ""
        duration_seconds = 1.0
        agent_name = "Infra Check"
        succeeded = False

    class _Agent:
        name = "Infra Check"

        def run(self, params=None, plan=False):
            # Mirrors BaseAgent.run. A fake written to whatever the caller
            # happened to pass is how the Graph fakes hid four real defects:
            # it only proves the code matches itself.
            return _Result()

    class _History:
        def start_run(self, **kw):
            return 1

        def finish_run(self, **kw):
            return None

    class _Supervisor:
        def review(self, **kw):
            return {"status": "failure", "headline": "critical down",
                    "key_findings": [], "action_required": False,
                    "action_items": [], "risk_level": "high",
                    "full_summary": "", "approved": False,
                    "reviewed_by": "test"}

        def format_review_for_console(self, review):
            return ""

        def _save_review(self, run_id, review):
            return None

    # build_components() is the real seam — cmd_run unpacks its 5-tuple. Patching
    # anything upstream of it just trips over cfg["agents"] and fails for a
    # reason unrelated to what this test asserts.
    monkeypatch.setattr(
        om, "build_components",
        lambda cfg: (None, None, _Supervisor(), _History(), {"infra_check": _Agent()}),
        raising=False,
    )

    # A list: cmd_run does " ".join(args.request), and "infra_check" being a known
    # key takes the direct-invocation path, so no router is involved.
    args = types.SimpleNamespace(request=["infra_check"], dry_run=False, plan=False,
                                 extra=[], yes=True)
    rc = om.cmd_run(args, {"_log_dir": "/tmp"})
    assert rc == 2, (
        "cmd_run must return the agent's returncode so main() can exit with it; "
        f"got {rc!r}. A None return is what made every Cloud Run execution "
        "report success."
    )


def test_main_propagates_a_nonzero_command_result(monkeypatch):
    """`main()` must exit with a command's non-zero return, not discard it."""
    import office_manager as om
    import pytest

    monkeypatch.setattr(sys, "argv", ["office_manager.py", "run", "infra_check"])
    monkeypatch.setattr(om, "load_config", lambda: {"_log_dir": "/tmp"}, raising=False)
    monkeypatch.setattr(om, "setup_logging", lambda d: None, raising=False)
    monkeypatch.setattr(om, "cmd_run", lambda a, c: 2, raising=False)

    with pytest.raises(SystemExit) as exc:
        om.main()
    assert exc.value.code == 2, (
        f"main() discarded a non-zero command result (exited {exc.value.code!r})"
    )
