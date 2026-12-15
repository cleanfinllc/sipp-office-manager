"""The scheduled 06:30 infra_check was RED every day 2026-11-03..11 because its
dashboard probe allowed 10 s and the scale-to-zero dashboard was cold."""
from __future__ import annotations

import socket
import urllib.error
from pathlib import Path

import pytest

from core.script_loader import load_script

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def ic():
    return load_script(ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py",
                       "infra_check_cold_start_test")


def _opener(outcomes, seen):
    def op(req, timeout):
        seen.append(timeout)
        o = outcomes.pop(0)
        if isinstance(o, BaseException):
            raise o
        return o
    return op


def test_a_cold_start_timeout_is_retried(ic):
    seen = []
    ok = object()
    got = ic._probe_with_cold_start_retry(
        "req", _opener([socket.timeout("The read operation timed out"), ok], seen))
    assert got is ok and seen == [25, 25]


def test_the_wrapped_urlerror_timeout_is_retried_too(ic):
    seen = []
    ok = object()
    err = urllib.error.URLError(socket.timeout("timed out"))
    assert ic._probe_with_cold_start_retry("r", _opener([err, ok], seen)) is ok


def test_two_timeouts_still_fail(ic):
    seen = []
    with pytest.raises(Exception, match="timed out"):
        ic._probe_with_cold_start_retry(
            "r", _opener([socket.timeout("timed out"), socket.timeout("timed out")], seen))
    assert len(seen) == 2


@pytest.mark.parametrize("exc", [
    urllib.error.HTTPError("u", 302, "Found", {}, None),
    urllib.error.HTTPError("u", 503, "Unavailable", {}, None),
    ConnectionRefusedError("refused"),
])
def test_an_answer_or_a_refusal_is_not_retried(ic, exc):
    seen = []
    with pytest.raises(type(exc)):
        ic._probe_with_cold_start_retry("r", _opener([exc], seen))
    assert seen == [25]


def test_budget_stays_under_the_load_balancer_cut(ic):
    assert all(t < 30 for t in ic.DASHBOARD_PROBE_TIMEOUTS)
    assert len(ic.DASHBOARD_PROBE_TIMEOUTS) == 2


def test_the_iap_probe_uses_the_retry(ic):
    src = (ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py").read_text()
    assert "resp = _probe_with_cold_start_retry(probe)" in src
