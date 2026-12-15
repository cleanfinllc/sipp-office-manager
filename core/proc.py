"""Process-tree execution and agent timeouts.

Three things lived as copies and were wrong in each:

* ``proc.kill()`` reaches only the direct child. An agent wrapper that spawns
  sub-steps kept writing after its run was recorded as TIMEOUT. Every child
  here starts its own session (``start_new_session=True``) so the whole group
  can be signalled with ``os.killpg``.
* A Cloud Run job's task timeout (1800 s / 3600 s) was shorter than or equal to
  the 3600 s ``BaseAgent`` used, so the platform killed the container before
  ``finish_run`` ran and the row stayed ``running``. ``SIPP_AGENT_TIMEOUT``
  (job timeout minus ``AGENT_TIMEOUT_MARGIN``) is injected by infra and read by
  ``agent_timeout()``, so the agent always loses the race to its own clock.
* ``SIPP_TRIGGER`` records who launched a run (``runs.triggered_by``).
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
import weakref
from dataclasses import dataclass

AGENT_TIMEOUT_MARGIN = 120          # seconds the agent clock ends before the job's
DEFAULT_AGENT_TIMEOUT = 3600        # local default (no Cloud Run job around it)
SCHEDULER_TIMEOUT_SLACK = 300       # scheduler waits this much longer than the agent
KILL_GRACE_SECONDS = 5

AGENT_TIMEOUT_ENV = "SIPP_AGENT_TIMEOUT"
TRIGGER_ENV = "SIPP_TRIGGER"
TRIGGERS = ("cli", "scheduler", "cloud_scheduler", "dashboard", "monthly_workflow")


def agent_timeout_for_job(job_timeout_secs: int) -> int:
    """The agent timeout a Cloud Run job of this task timeout should inject."""
    return max(int(job_timeout_secs) - AGENT_TIMEOUT_MARGIN, 60)


def agent_timeout(default: int = DEFAULT_AGENT_TIMEOUT, environ=None) -> int:
    """Seconds an agent may run: ``SIPP_AGENT_TIMEOUT`` when set to a positive int."""
    raw = (environ if environ is not None else os.environ).get(AGENT_TIMEOUT_ENV, "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def scheduler_timeout(default_agent_timeout: int = DEFAULT_AGENT_TIMEOUT) -> int:
    """The scheduler must outlive the agent's own timeout so the agent records
    its TIMEOUT itself instead of being killed from outside mid-record."""
    return default_agent_timeout + SCHEDULER_TIMEOUT_SLACK


def current_trigger(default: str = "cli", environ=None) -> str:
    raw = ((environ if environ is not None else os.environ).get(TRIGGER_ENV) or "").strip()
    return raw or default


_LIVE: "weakref.WeakSet[subprocess.Popen]" = weakref.WeakSet()


def popen_tree(cmd, **kwargs) -> subprocess.Popen:
    """``subprocess.Popen`` in a NEW SESSION so ``kill_tree`` can reach every
    descendant. Callers must not pass their own ``start_new_session``."""
    kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    _LIVE.add(proc)
    return proc


def kill_all_live(grace: float = KILL_GRACE_SECONDS) -> int:
    """Kill every tree this process started and has not reaped (SIGTERM path)."""
    n = 0
    for proc in list(_LIVE):
        if proc.poll() is None:
            kill_tree(proc, grace)
            n += 1
    return n


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    # Children start their own session, so the group id IS the leader's pid.
    # ``os.getpgid(pid)`` raises once the leader has exited and been reaped —
    # exactly when a wrapper died on TERM and its sub-steps are still writing —
    # and the group was then never signalled.
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        pgid = proc.pid
    except PermissionError:
        return
    try:
        if pgid == os.getpgid(0):
            raise OSError("child shares our process group")
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    except OSError:
        try:
            proc.send_signal(sig)
        except Exception:
            pass


def kill_tree(proc: subprocess.Popen, grace: float = KILL_GRACE_SECONDS) -> None:
    """SIGTERM the whole process group, then SIGKILL what is left."""
    _signal_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    # Escalate regardless of the leader: a wrapper can exit on TERM while a
    # sub-step in the same group ignores it.
    _signal_group(proc, signal.SIGKILL)
    try:
        proc.wait(timeout=grace)
    except Exception:
        pass


@dataclass
class TreeResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool


def run_tree(cmd, timeout: float, **kwargs) -> TreeResult:
    """Run *cmd* to completion; on timeout kill the whole process tree.

    Output is captured (``capture_output`` semantics). ``returncode`` is -1 on
    timeout, matching what ``BaseAgent`` records.
    """
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)
    kwargs.setdefault("text", True)
    proc = popen_tree(cmd, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
        return TreeResult(proc.returncode, out or "", err or "", False)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=KILL_GRACE_SECONDS)
        except Exception:
            out, err = "", ""
        return TreeResult(-1, out or "", err or "", True)


def make_sigterm_handler(history, run_id: int, started_at: float, exit_fn=None, now=time.time):
    """Handler for SIGTERM that records the run before the process dies.

    Cloud Run stops a task that outlives its timeout; without this the process
    vanishes and ``runs`` keeps the row at ``running`` until a reaper closes it.
    The handler kills the agent's process tree, writes ``rc=-15`` with a reason
    ``finish_run`` keeps, and exits 143. It never raises out of the handler.
    """
    import sys as _sys

    exit_fn = exit_fn or _sys.exit

    def _handler(signum, frame):
        duration = max(now() - started_at, 0.0)
        try:
            kill_all_live()
        except Exception:
            pass
        try:
            history.finish_run(
                run_id=run_id, returncode=-15, stdout="",
                stderr=(f"SIGTERM received after {duration:.0f}s: the platform is "
                        "stopping this task (task timeout or shutdown). The agent was "
                        "killed before it finished."),
                duration_secs=duration)
        except Exception:
            pass
        exit_fn(128 + signal.SIGTERM)

    return _handler
