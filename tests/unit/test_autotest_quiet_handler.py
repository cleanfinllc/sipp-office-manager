"""A 200 whose handler logged nothing is a pass, not a "no correlation" finding.

sipp-autotest exited red in 6 of its 16 runs to 2026-12-08, every time on
``no_correlation`` for a page that worked: /api/om/incidents at 12:37:16Z had a
request-log entry (200, trace 55f9…) and no app log on that trace, because a
successful read logs nothing. ``correlate()`` scored that "none" — the same as
"the request never reached Cloud Logging" — so whether a run went red depended
on an unrelated request happening to log inside the +/-2s fallback window.

Entries below are shaped like the real Cloud Logging rows.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

REV = {"resource": {"labels": {"revision_name": "sipp-dashboard-00123-abc"}}}
TRACE = "projects/p/traces/55f9583573afd9eecb7173f7c8007c4e"


def _request(status=200, ts="2026-12-08T12:37:16.737717Z", trace=TRACE):
    return {**REV, "timestamp": ts, "trace": trace,
            "httpRequest": {"requestUrl": "https://dash.example/api/om/incidents",
                            "status": status}}


def _app_log(ts, trace=""):
    e = {**REV, "timestamp": ts, "jsonPayload": {"message": "x"}}
    if trace:
        e["trace"] = trace
    return e


@pytest.fixture
def telem(monkeypatch):
    name = "telemetry_quiet_handler_under_test"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "tests" / "autonomous" / "tools" / "telemetry.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    yield lambda view: (monkeypatch.setattr(mod, "merged_view", lambda *a, **k: view), mod)[1]
    sys.modules.pop(name, None)


def _verdict(quality, results):
    from tests.autonomous.orchestrator.model import Component
    from tests.autonomous.orchestrator.verdict import review_telemetry_evidence
    return review_telemetry_evidence(Component(scenario_id="s"), [{
        "path": "/api/om/incidents", "correlation_quality": quality, "results": results}])


def test_a_logged_request_with_a_quiet_handler_is_request_quality(telem):
    mod = telem([_request()])
    out = mod.correlate("/api/om/incidents", None, "m", "acme", None)
    assert out["correlation_quality"] == "request"
    assert out["total_matches"] == 1


def test_no_request_in_cloud_logging_is_still_none(telem):
    mod = telem([_app_log("2026-12-08T12:37:16Z")])
    assert mod.correlate("/api/om/incidents", None, "m", "acme", None)[
        "correlation_quality"] == "none"


def test_exact_and_fallback_are_unchanged(telem):
    mod = telem([_request(), _app_log("2026-12-08T12:37:16.8Z", trace=TRACE)])
    assert mod.correlate("/api/om/incidents", None, "m", "acme", None)[
        "correlation_quality"] == "exact"
    mod = telem([_request(trace=""), _app_log("2026-12-08T12:37:17Z")])
    assert mod.correlate("/api/om/incidents", None, "m", "acme", None)[
        "correlation_quality"] == "fallback"


def test_request_quality_is_green(telem):
    mod = telem([_request()])
    out = mod.correlate("/api/om/incidents", None, "m", "acme", None)
    v = _verdict(out["correlation_quality"], out["results"])
    assert v.color == "green", v.findings


def test_a_5xx_in_the_request_log_is_a_server_error(telem):
    """Passing "request" must not hide a 5xx: the verdict read only
    kind == "response", which correlate() never emits."""
    mod = telem([_request(status=502)])
    out = mod.correlate("/api/om/incidents", None, "m", "acme", None)
    v = _verdict(out["correlation_quality"], out["results"])
    assert v.color == "yellow"
    assert [f["type"] for f in v.findings] == ["server_error"]
    assert v.findings[0]["status"] == 502
