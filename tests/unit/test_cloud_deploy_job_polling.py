"""Guard: how the live cloud suite starts and waits for a Cloud Run Job.

Both behaviours here were learned from a real failure, and both are the kind that
recur silently.

1. ``--async`` is required when launching. gcloud's help says of ``--wait``:
   *"If not set, gcloud exits successfully when the execution has started."*
   Measured 2026-09-24: that is not what happens. Without ``--async`` the call
   blocked past a 120s subprocess budget — twice, on two different jobs — because
   it waits for the execution to be *running*, which includes pulling a large
   jobs image. With ``--async`` the same call returns in 2.3s. The symptom is
   nasty: the suite reports "could not start <job> (rc=1) stderr: timed out",
   which reads as a broken job when the job was fine.

2. ``Completed\\tUnknown`` is NOT terminal. Cloud Run reports that condition type
   with status ``Unknown`` while an execution is still being judged, and treating
   it as terminal failed a job that was mid-run (executions kx68d and r5zrr).

These do not need the cloud: the gcloud call is stubbed, and a fake clock keeps
the polling loop instant.
"""
from __future__ import annotations

import subprocess

import pytest

import tests.test_cloud_deploy as tcd


class _FakeClock:
    """A monotonic clock that only advances when something sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = _FakeClock()
    monkeypatch.setattr(tcd, "time", fake)
    return fake


def _stub_gcloud(monkeypatch, describe_statuses):
    """Stub `_gcloud_exec`; `describe_statuses` is consumed one per describe call."""
    calls = []
    pending = list(describe_statuses)

    def fake_exec(args, timeout=120):
        calls.append(list(args))
        if "execute" in args:
            return subprocess.CompletedProcess(args, 0, "sipp-x-abc123\n", "")
        status = pending.pop(0) if pending else ""
        return subprocess.CompletedProcess(args, 0, f"{status}\n", "")

    monkeypatch.setattr(tcd, "_gcloud_exec", fake_exec)
    return calls


def test_launch_uses_async_and_never_wait(monkeypatch, clock):
    """Without --async the launch blocks past its budget (measured 2/2 jobs)."""
    calls = _stub_gcloud(monkeypatch, ["Completed\tTrue"])
    execution, status = tcd._execute_job_and_wait("sipp-infra-check")

    launch = calls[0]
    assert "execute" in launch
    assert "--async" in launch, (
        "the launch must pass --async: without it gcloud waits for the execution "
        "to be RUNNING and blows the subprocess budget"
    )
    assert "--wait" not in launch, "--wait reintroduces the very block --async removes"
    assert execution == "sipp-x-abc123"
    assert status.endswith("True")


def test_completed_unknown_keeps_polling(monkeypatch, clock):
    """`Completed\tUnknown` means still being judged, not finished."""
    _stub_gcloud(monkeypatch, ["Completed\tUnknown", "Completed\tUnknown", "Completed\tTrue"])

    execution, status = tcd._execute_job_and_wait("sipp-infra-check")

    assert status.endswith("True"), (
        f"an Unknown status must not be treated as terminal (got {status!r})"
    )
    assert clock.sleeps == 2, "should have polled twice before the terminal status"


def test_completed_false_is_terminal(monkeypatch, clock):
    """A failed job must be reported, not waited on forever."""
    _stub_gcloud(monkeypatch, ["Completed\tFalse"])

    _, status = tcd._execute_job_and_wait("sipp-infra-check")

    assert status.endswith("False")
    assert clock.sleeps == 0, "a definitive False needs no further polling"


def test_exhausting_the_budget_returns_an_empty_status(monkeypatch, clock):
    """Never terminal inside the budget -> "" so the caller's assert explains it."""
    _stub_gcloud(monkeypatch, ["Completed\tUnknown"] * 500)

    execution, status = tcd._execute_job_and_wait("sipp-infra-check")

    assert execution == "sipp-x-abc123"
    assert status == "", "an unfinished execution must not report a status"