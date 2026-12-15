"""Prove the autonomous harness safety rails actually refuse.

docs/internal/CLINE_PROMPT_AUTONOMOUS_TEST.md verification gate 5: ``probe.py`` rejects
non-allowlisted mutations, ``verify.py promote`` rejects without ``--confirm``.
These are pure-function tests — no network, no gcloud, no repo writes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.autonomous.tools import ledger  # noqa: E402
from tests.autonomous.tools.probe import WRITES_SCRATCH, allow_mutation  # noqa: E402
from tests.autonomous.tools.session import token_expiry  # noqa: E402
from tests.autonomous.tools.telemetry import _fallback, _revision  # noqa: E402
from tests.autonomous.tools.verify import promote_allowed, rollback_command  # noqa: E402


# ── probe.py — the mutation allowlist ─────────────────────────────────────────

def test_probe_allows_all_gets():
    allowed, _ = allow_mutation("GET", "/api/runs?limit=1", allow_writes=False)
    assert allowed


@pytest.mark.parametrize("path", [
    "/api/ap/dismiss",
    "/api/ap/delete",
    "/api/terms/ingest/apply",
    "/api/runs/delete",
    "/api/storage/inbox-move",
])
def test_probe_refuses_mutations_without_allow_writes(path):
    allowed, reason = allow_mutation("POST", path, allow_writes=False)
    assert not allowed
    assert "allow-writes" in reason


def test_probe_refuses_mutations_with_allow_writes_but_off_allowlist():
    allowed, reason = allow_mutation("POST", "/api/ap/dismiss", allow_writes=True)
    assert not allowed
    assert "not on the writes_scratch allowlist" in reason


def test_probe_allows_writes_scratch_tier_with_allow_writes():
    for method, path in [("PUT", "/api/me/prompts"), ("POST", "/api/storage/scenarios")]:
        allowed, _ = allow_mutation(method, path, allow_writes=True)
        assert allowed


def test_writes_scratch_allowlist_is_exactly_the_documented_tier():
    assert WRITES_SCRATCH == frozenset({
        "PUT /api/me/prompts",
        "POST /api/storage/scenarios",
    })


# ── verify.py — the human-gated promote ───────────────────────────────────────

def test_promote_refuses_without_confirm():
    allowed, reason = promote_allowed(confirm=False, unattended=False)
    assert not allowed
    assert "human-gated" in reason


def test_promote_opens_with_confirm():
    allowed, _ = promote_allowed(confirm=True, unattended=False)
    assert allowed


def test_promote_opens_with_unattended_flag():
    allowed, _ = promote_allowed(confirm=False, unattended=True)
    assert allowed


def test_rollback_command_pins_a_named_revision():
    cmd = rollback_command("sipp-dashboard-00002-abc")
    assert "--to-revisions" in cmd
    assert "sipp-dashboard-00002-abc=100" in cmd


def test_rollback_command_without_a_revision_is_not_a_runnable_promote():
    """`--to-latest` is a promote, not a rollback.

    Both call sites used to invoke rollback_command() with no argument, so the
    "ready to paste" rollback printed after a promote re-promoted the revision
    being rolled back from. With no target the helper must hand over an
    instruction to find one, never a command that rolls forward.
    """
    cmd = rollback_command()
    assert "--to-latest" not in cmd
    assert cmd.lstrip().startswith("#")
    assert "revisions list" in cmd


# ── telemetry.py — the trace join must be honest about how it joined ──────────

def test_entry_trace_reads_the_promoted_top_level_field():
    """Cloud Logging lifts logging.googleapis.com/trace onto LogEntry.trace and
    removes it from jsonPayload, so a payload-only read never matches."""
    from tests.autonomous.tools.telemetry import entry_trace
    assert entry_trace({"trace": "projects/p/traces/abc"}) == "projects/p/traces/abc"
    # Payload form still honoured for any producer that was not normalised.
    assert entry_trace(
        {"jsonPayload": {"logging.googleapis.com/trace": "projects/p/traces/z"}}
    ) == "projects/p/traces/z"
    assert entry_trace({}) == ""


def test_correlate_reports_exact_only_when_it_joined_by_trace(monkeypatch):
    from tests.autonomous.tools import telemetry as telemetry_mod

    trace = "projects/p/traces/abc"

    def _fake_stream(stack, stream, since, project, until=None):
        if stream == "requests":
            return [{
                "timestamp": "2026-08-15T12:00:00Z",
                "httpRequest": {"requestUrl": "https://x/api/runs", "status": 500},
                "trace": trace,
                "resource": {"labels": {"revision_name": "rev-a"}},
            }]
        return [{
            "timestamp": "2026-08-15T12:00:01Z",
            "trace": trace,                       # promoted, as Cloud Logging stores it
            "jsonPayload": {"message": "boom"},
            "resource": {"labels": {"revision_name": "rev-a"}},
        }]

    monkeypatch.setattr(telemetry_mod, "stream_entries", _fake_stream)
    out = telemetry_mod.correlate("/api/runs", 500, "marker", "acme", None)
    assert out["correlation_quality"] == "exact"
    assert out["exact_matches"] == 1
    assert out["fallback_matches"] == 0


def test_correlate_reports_fallback_when_the_trace_did_not_join(monkeypatch):
    """The +/-2s window is a legitimate degradation and must be NAMED as one."""
    from tests.autonomous.tools import telemetry as telemetry_mod

    def _fake_stream(stack, stream, since, project, until=None):
        if stream == "requests":
            return [{
                "timestamp": "2026-08-15T12:00:00Z",
                "httpRequest": {"requestUrl": "https://x/api/runs", "status": 500},
                "trace": "projects/p/traces/abc",
                "resource": {"labels": {"revision_name": "rev-a"}},
            }]
        return [{                                  # same window, no trace
            "timestamp": "2026-08-15T12:00:01Z",
            "jsonPayload": {"message": "boom"},
            "resource": {"labels": {"revision_name": "rev-a"}},
        }]

    monkeypatch.setattr(telemetry_mod, "stream_entries", _fake_stream)
    out = telemetry_mod.correlate("/api/runs", 500, "marker", "acme", None)
    assert out["correlation_quality"] == "fallback"
    assert out["exact_matches"] == 0
    assert out["fallback_matches"] == 1


# ── ledger.py — append-only, never rewritten ──────────────────────────────────

def test_ledger_roundtrip_append_load_render(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "FINDINGS", tmp_path)
    rid = ledger.append_record({
        "session": "test-session",
        "scenario": "ap-triage-walkthrough",
        "severity": "high",
        "browser_evidence": "screenshot: 500 in triage-kpis",
        "log_evidence": "trace xyz, revision sipp-dashboard-00005-8pw",
        "revision": "sipp-dashboard-00005-8pw",
        "patch_status": "pending",
    })
    assert rid == "F-1"
    records = ledger.load_records("test-session")
    assert len(records) == 1
    assert records[0]["scenario"] == "ap-triage-walkthrough"
    # Append-only: a second record must not rewrite the first
    ledger.append_record({"session": "test-session", "scenario": "second", "severity": "low"})
    assert len(ledger.load_records("test-session")) == 2
    # IDs are sequential per session
    assert ledger.load_records("test-session")[1]["id"] == "F-2"
    md = ledger.render_report("test-session")
    assert "Autonomous findings" in md
    assert "ap-triage-walkthrough" in md

# ── telemetry.py — pure correlation helpers ───────────────────────────────────

def _entry(ts: str, rev: str, payload: dict | None = None, is_request: bool = False) -> dict:
    e: dict = {
        "timestamp": ts,
        "resource": {"labels": {"revision_name": rev}},
    }
    if is_request:
        e["httpRequest"] = {"requestUrl": "https://x/api/runs?limit=1", "status": 200}
    if payload is not None:
        e["jsonPayload"] = payload
    return e


def test_telemetry_revision_reports_revision_name():
    e = _entry("2026-08-15T12:00:00Z", "sipp-dashboard-00005-8pw")
    assert _revision(e) == "sipp-dashboard-00005-8pw"


def test_telemetry_fallback_matches_same_revision_within_2s():
    match = _entry("2026-08-15T12:00:00Z", "sipp-dashboard-00005-8pw", is_request=True)
    view = [
        _entry("2026-08-15T12:00:01Z", "sipp-dashboard-00005-8pw", {"message": "boom"}),
        _entry("2026-08-15T12:00:03Z", "sipp-dashboard-00005-8pw", {"message": "too late"}),
        _entry("2026-08-15T12:00:00Z", "sipp-dashboard-other", {"message": "other rev"}),
    ]
    hits = _fallback(view, match)
    assert len(hits) == 1
    assert hits[0]["jsonPayload"]["message"] == "boom"


def test_telemetry_fallback_skips_request_entries():
    match = _entry("2026-08-15T12:00:00Z", "rev-a", is_request=True)
    view = [_entry("2026-08-15T12:00:00Z", "rev-a", is_request=True)]
    assert _fallback(view, match) == []


def test_telemetry_correlate_always_reports_the_request_log_entry(monkeypatch):
    """Gate 4: correlate returns the matching request-log entry with a revision
    name even when no app-log entries share its trace."""
    from tests.autonomous.tools import telemetry as telemetry_mod

    def _fake_stream(stack, stream, since, project, until=None):
        if stream == "requests":
            return [{
                "timestamp": "2026-08-15T12:00:00Z",
                "httpRequest": {"requestUrl": "https://x/api/runs?limit=1", "status": 200},
                "trace": "trace-abc",
                "resource": {"labels": {"revision_name": "sipp-dashboard-00005-8pw"}},
            }]
        return []

    monkeypatch.setattr(telemetry_mod, "stream_entries", _fake_stream)
    out = telemetry_mod.correlate("/api/runs", None, "marker", "acme", None)
    results = out["results"]
    assert len(results) == 1
    assert results[0]["kind"] == "request-log"
    assert results[0]["revision"] == "sipp-dashboard-00005-8pw"
    assert results[0]["request_status"] == 200
    # Nothing correlated to it, so the quality is NOT "exact" (the old
    # accounting answered "exact" on 0 >= 0, so a request nothing joined to
    # presented itself as a trace-exact correlation). It is "request": the
    # request was logged and its handler wrote nothing — which is not "none"
    # (no request in Cloud Logging) either. tests/unit/test_autotest_quiet_handler.py.
    assert out["correlation_quality"] == "request"
    assert out["exact_matches"] == 0 and out["fallback_matches"] == 0


# ── session.py — token/config handling ────────────────────────────────────────

def test_session_render_config_replaces_token(tmp_path, monkeypatch):
    from tests.autonomous.tools import session as session_mod
    src = tmp_path / "template.json"
    src.write_text(json.dumps({"x": "__IAP_TOKEN__"}))
    monkeypatch.setattr(session_mod, "TEMPLATE", src)
    dest = tmp_path / "rendered.json"
    out = session_mod.render_config("abc123", dest)
    assert out == dest
    assert "__IAP_TOKEN__" not in dest.read_text()
    assert '"abc123"' in dest.read_text()


def test_session_token_expiry_parses_jwt():
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"exp": 1750000000}).encode()).decode()
    token = f"header.{payload}.sig"
    assert token_expiry(token) != ""


def test_session_token_expiry_empty_on_garbage():
    assert token_expiry("not-a-jwt") == ""

