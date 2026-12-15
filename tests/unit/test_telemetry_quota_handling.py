"""A Cloud Logging read-quota exhaustion must never look like "nothing there".

Measured live 2026-08-18: an autonomous-orchestrator gate-6 run against real
production made ~2 log-read calls per scenario across 21 scenarios in ~13
minutes, on top of two other gates that had just run — Cloud Logging's
per-project "Read requests per minute" quota gave up five separate times
during the run. Every downstream layer treated the resulting empty read
exactly like "the log read succeeded and genuinely found nothing":
``tail_logs.py`` exited 1 same as any other error, ``telemetry.py`` printed a
WARN and returned ``[]``, ``correlate()`` reported ``correlation_quality:
"none"``, and ``verdict.py`` scored that as a real ``no_correlation``
finding. The result was 20 false "defect" findings across an
otherwise-healthy dashboard — re-checking one of the flagged paths a few
minutes later, with quota recovered, showed it working fine all along.

The fix threads ONE new signal through four layers, each pinned here:

  1. scripts/tail_logs.py    — retries a 429 with bounded backoff; if still
                                exhausted, exits 2 (never sys.exit(1), which
                                is indistinguishable from a real error)
  2. telemetry.py             — exit 2 raises QuotaExceeded, not "WARN + []"
  3. telemetry.py::correlate  — QuotaExceeded -> correlation_quality="unavailable"
  4. verdict.py                — "unavailable" -> finding type
                                "telemetry_unavailable", NOT "no_correlation"
  5. decision.py               — an attempt whose findings are ALL
                                telemetry_unavailable retries; a MIXED attempt
                                (a real finding alongside it) still escalates —
                                a rate limit on one path must never excuse a
                                genuine defect on another
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── Layer 1: scripts/tail_logs.py ────────────────────────────────────────────

@pytest.fixture
def tl():
    mod = _load("tail_logs_quota_under_test", ROOT / "scripts" / "tail_logs.py")
    yield mod
    sys.modules.pop("tail_logs_quota_under_test", None)


class _HTTPError429(Exception):
    code = 429

    def read(self):
        return b'{"error":{"message":"Quota exceeded"}}'


class _HTTPError403(Exception):
    code = 403

    def read(self):
        return b'{"error":{"message":"Permission denied"}}'


def test_a_429_retries_with_backoff_then_raises_quota_exceeded(tl, monkeypatch):
    import urllib.error
    monkeypatch.setattr(urllib.error, "HTTPError", _HTTPError429, raising=False)
    calls = {"n": 0}
    sleeps = []

    def _fake_urlopen(*a, **k):
        calls["n"] += 1
        raise _HTTPError429()

    monkeypatch.setattr(tl.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(tl.time, "sleep", lambda s: sleeps.append(s))

    with pytest.raises(tl.QuotaExceeded):
        tl._fetch("token", "proj", "filter", 50)

    assert calls["n"] == tl.QUOTA_MAX_RETRIES + 1
    assert sleeps == [3, 6, 12]   # doubling backoff, never open-ended


def test_a_non_429_http_error_is_not_retried(tl, monkeypatch):
    """A genuine error (auth, permissions) must stay loud immediately —
    retrying it would just delay a real failure, not fix a transient one."""
    import urllib.error
    monkeypatch.setattr(urllib.error, "HTTPError", _HTTPError403, raising=False)
    calls = {"n": 0}

    def _fake_urlopen(*a, **k):
        calls["n"] += 1
        raise _HTTPError403()

    monkeypatch.setattr(tl.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(tl.time, "sleep", lambda s: (_ for _ in ()).throw(
        AssertionError("must not sleep/retry a non-429 error")))

    with pytest.raises(SystemExit):
        tl._fetch("token", "proj", "filter", 50)
    assert calls["n"] == 1


def test_a_429_that_clears_on_retry_succeeds_normally(tl, monkeypatch):
    import urllib.error
    monkeypatch.setattr(urllib.error, "HTTPError", _HTTPError429, raising=False)
    calls = {"n": 0}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"entries":[{"a":1}]}'

    def _fake_urlopen(*a, **k):
        calls["n"] += 1
        if calls["n"] < 2:
            raise _HTTPError429()
        return _Resp()

    monkeypatch.setattr(tl.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(tl.json, "load", lambda f: {"entries": [{"a": 1}]})
    monkeypatch.setattr(tl.time, "sleep", lambda s: None)

    assert tl._fetch("token", "proj", "filter", 50) == [{"a": 1}]
    assert calls["n"] == 2


def test_main_exits_2_on_quota_exceeded_not_1(tl, monkeypatch, capsys):
    """Exit 2 is the signal telemetry.py keys on. Exit 1 (sys.exit's default)
    is indistinguishable from every other kind of failure — that collapse is
    the root cause this whole fix exists to close."""
    monkeypatch.setattr(sys, "argv", ["tail_logs.py", "--stack", "acme"])
    monkeypatch.setattr(tl, "_resolve_project", lambda args: "proj")
    monkeypatch.setattr(tl, "_adc_token", lambda: "tok")
    monkeypatch.setattr(tl, "_fetch", lambda *a, **k: (_ for _ in ()).throw(
        tl.QuotaExceeded("Logging API 429 after 3 retries")))

    rc = tl.main()
    assert rc == 2
    assert "429" in capsys.readouterr().err


# ── Layer 2+3: tests/autonomous/tools/telemetry.py ───────────────────────────

@pytest.fixture
def telem():
    mod = _load("telemetry_quota_under_test",
                ROOT / "tests" / "autonomous" / "tools" / "telemetry.py")
    yield mod
    sys.modules.pop("telemetry_quota_under_test", None)


def test_stream_entries_raises_quota_exceeded_on_exit_2(telem, monkeypatch):
    monkeypatch.setattr(
        telem.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0] if a else [], telem.TAIL_LOGS_QUOTA_EXCEEDED,
            stdout="", stderr="ERROR: Logging API 429 after 3 retries"))
    with pytest.raises(telem.QuotaExceeded):
        telem.stream_entries("acme", "app", "1h", None)


def test_stream_entries_exit_1_still_warns_and_returns_empty(telem, monkeypatch, capsys):
    """Only exit 2 is special. Every other nonzero exit keeps today's lenient
    behaviour — this fix must not make ordinary errors louder than before."""
    monkeypatch.setattr(
        telem.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0] if a else [], 1,
                                                     stdout="", stderr="boom"))
    assert telem.stream_entries("acme", "app", "1h", None) == []
    assert "WARN" in capsys.readouterr().err


def test_correlate_reports_unavailable_not_none_on_quota_exhaustion(telem, monkeypatch):
    def _raise(*a, **k):
        raise telem.QuotaExceeded("Logging API 429 after 3 retries")

    monkeypatch.setattr(telem, "merged_view", _raise)
    out = telem.correlate("/api/runs", None, "marker", "acme", None)
    assert out["correlation_quality"] == "unavailable"
    assert out["results"] == []
    assert "429" in out["quota_error"]


def test_correlate_unavailable_cli_message_is_distinct(telem, monkeypatch, capsys):
    """The CLI must not print "no matching request-log entries found" for a
    quota failure — that phrasing reads as "nothing happened", which is
    exactly the false conclusion this fix exists to prevent."""
    class _Args:
        path = "/api/runs"; status = None; since = "marker"
        stack = "acme"; project = None; trace = None; label = None
        page = 1; page_size = 500

    monkeypatch.setattr(telem, "correlate", lambda *a, **k: {
        "results": [], "correlation_quality": "unavailable",
        "exact_matches": 0, "fallback_matches": 0, "page": 1, "page_size": 500,
        "total_matches": 0, "total_pages": 1, "quota_error": "429 after 3 retries",
    })
    telem._print_correlate(_Args())
    err = capsys.readouterr().err
    assert "UNAVAILABLE" in err
    assert "no matching request-log entries found" not in err


# ── Layer 4: verdict.py ───────────────────────────────────────────────────────

def test_verdict_types_quota_unavailable_distinctly_from_no_correlation():
    from tests.autonomous.orchestrator.verdict import review_telemetry_evidence
    from tests.autonomous.orchestrator.model import Component

    comp = Component(scenario_id="s")
    v = review_telemetry_evidence(comp, [{
        "path": "/api/runs", "correlation_quality": "unavailable",
        "quota_error": "429 after 3 retries", "results": [],
    }])
    assert v.color == "yellow"      # still not proof of correctness
    assert v.findings[0]["type"] == "telemetry_unavailable"
    assert v.findings[0]["type"] != "no_correlation"


def test_verdict_none_is_unchanged():
    from tests.autonomous.orchestrator.verdict import review_telemetry_evidence
    from tests.autonomous.orchestrator.model import Component

    comp = Component(scenario_id="s")
    v = review_telemetry_evidence(comp, [{
        "path": "/api/runs", "correlation_quality": "none", "results": [],
    }])
    assert v.findings[0]["type"] == "no_correlation"


# ── Layer 5: decision.py ──────────────────────────────────────────────────────

def test_quota_only_findings_retry_via_heuristic():
    from tests.autonomous.orchestrator.decision import DecisionEngine
    from tests.autonomous.orchestrator.model import Attempt, Component, Verdict

    comp = Component(scenario_id="admin-runs-table", tab="admin")
    att = Attempt(number=1, verdict=Verdict(
        color="yellow", summary="1 telemetry finding(s)",
        findings=[{"type": "telemetry_unavailable", "path": "/api/runs",
                  "detail": "429 after 3 retries"}]))
    d = DecisionEngine(llm=None, enabled=False).review_attempt(comp, att)
    assert d.action == "retry"
    assert "harness" in d.rationale.lower() or "quota" in d.rationale.lower()


def test_mixed_quota_and_real_finding_still_escalates():
    """The safety property: a rate limit on ONE path must never excuse a
    genuine defect on another finding in the same attempt."""
    from tests.autonomous.orchestrator.decision import DecisionEngine
    from tests.autonomous.orchestrator.model import Attempt, Component, Verdict

    comp = Component(scenario_id="admin-runs-table", tab="admin")
    att = Attempt(number=1, verdict=Verdict(
        color="red", summary="2 telemetry finding(s)",
        findings=[
            {"type": "telemetry_unavailable", "path": "/api/runs"},
            {"type": "server_error", "path": "/api/kpis", "status": 500},
        ]))
    d = DecisionEngine(llm=None, enabled=False).review_attempt(comp, att)
    assert d.action != "retry"
    assert d.action == "escalate"
