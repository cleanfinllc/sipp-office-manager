"""remediate() runs the verify ladder — L2 only, and NEVER promotes.

The wiring under test (loop.remediate): record the finding, root-cause it with
a bounded LLM call, then deploy ``ctx.candidate_image`` as a --no-traffic L2
revision and require Ready. The autonomous path must not be able to switch
live traffic — L3 stays behind the human gate in tests/autonomous/tools/
verify.py — and without a candidate image the ladder is skipped with a NAMED
reason rather than faked as run.

Also pinned: ladder.l2_tagged_revision resolves the real ``<service>-<hash>``
revision name via verify.py's shared helpers instead of the two copied bugs
that made every ladder deploy report "not Ready" (polling ``<service>-<tag>``,
a name that never exists, and reading conditions[0] instead of type=Ready).

Pure unit tests: fakes only — no gcloud, no network, no ledger writes.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.autonomous.orchestrator import ladder as ladder_mod  # noqa: E402
from tests.autonomous.orchestrator import loop as loop_mod  # noqa: E402
from tests.autonomous.orchestrator import rca as rca_mod  # noqa: E402
from tests.autonomous.orchestrator import runs as runs_mod  # noqa: E402
from tests.autonomous.orchestrator.decision import Decision  # noqa: E402
from tests.autonomous.orchestrator.ladder import LadderResult  # noqa: E402
from tests.autonomous.orchestrator.model import (  # noqa: E402
    Attempt,
    Component,
    SessionContext,
    Verdict,
)


def _ctx(**kw) -> SessionContext:
    return SessionContext(session_id="auto-test", stack="acme", remediate=True, **kw)


def _failing_attempt() -> Attempt:
    att = Attempt(
        number=1,
        verdict=Verdict(color="red", summary="server_error",
                        findings=[{"type": "server_error", "path": "/api/runs"}]),
        telemetry=[{"path": "/api/runs", "correlation_quality": "fallback"}],
    )
    att.decision = Decision(action="remediate", severity="high",
                            suspect_files=["dashboard/app.py"])
    return att


@pytest.fixture
def wired(monkeypatch):
    """Neutralise the ledger and the LLM; capture every ladder call."""
    calls = {"l2": [], "promote": [], "findings": []}

    def fake_record_finding(**kw):
        calls["findings"].append(kw)
        return "finding-001"

    monkeypatch.setattr(runs_mod, "record_finding", fake_record_finding)
    monkeypatch.setattr(rca_mod, "orchestrator_llm", lambda: None)

    def fake_l2(image, tag_num, region="us-central1"):
        calls["l2"].append((image, tag_num))
        return LadderResult(rung="L2", success=True,
                            revision="sipp-dashboard-00099-abc")

    monkeypatch.setattr(ladder_mod, "l2_tagged_revision", fake_l2)

    def promote_must_not_run(*a, **kw):
        calls["promote"].append(a)
        raise AssertionError("remediate() must never reach L3 promote")

    monkeypatch.setattr(ladder_mod, "l3_promote", promote_must_not_run)
    return calls


def test_no_candidate_image_skips_the_ladder_with_a_named_reason(wired):
    r = loop_mod.remediate(Component(scenario_id="s", title="t", tab="ap"),
                           _failing_attempt(), _ctx())
    assert r.applied is True                      # the finding still lands
    assert "ladder skipped: no --candidate-image" in r.patch_summary
    assert wired["l2"] == []                      # nothing was deployed
    assert wired["findings"]                      # ledger got the finding


def test_candidate_image_runs_l2_and_records_the_revision(wired):
    r = loop_mod.remediate(Component(scenario_id="s", title="t", tab="ap"),
                           _failing_attempt(),
                           _ctx(candidate_image="registry/img@sha256:abc"))
    assert wired["l2"] and wired["l2"][0][0] == "registry/img@sha256:abc"
    assert r.applied is True
    assert r.revision == "sipp-dashboard-00099-abc"
    assert "L2 Ready" in r.patch_summary
    assert wired["promote"] == []                 # L3 never ran


def test_l2_failure_marks_the_remediation_not_applied(wired, monkeypatch):
    monkeypatch.setattr(
        ladder_mod, "l2_tagged_revision",
        lambda image, tag_num, region="us-central1": LadderResult(
            rung="L2", success=False, error="Revision not Ready"),
    )
    r = loop_mod.remediate(Component(scenario_id="s", title="t", tab="ap"),
                           _failing_attempt(),
                           _ctx(candidate_image="registry/img@sha256:abc"))
    assert r.applied is False                     # ends the inner loop
    assert "L2 rung failed" in r.error
    assert wired["findings"]                      # the finding was still recorded


def test_rca_suspects_are_merged_into_the_ledger_record(wired):
    """The ledger carries both the reviewer's and the RCA's suspect files."""
    loop_mod.remediate(Component(scenario_id="s", title="t", tab="ap"),
                       _failing_attempt(), _ctx())
    suspects = wired["findings"][0]["suspect_files"]
    assert "dashboard/app.py" in suspects         # the decision engine's
    # llm=None + correlation_quality "fallback" → deterministic RCA fallback
    # names the telemetry path, appended after the reviewer's list.
    assert "/api/runs" in suspects


# ── ladder L2 uses verify.py's fixed resolution, not its old copied bugs ─────

def test_ladder_l2_resolves_the_real_revision_name(monkeypatch):
    import tests.autonomous.tools.verify as verify_mod

    deploys = []

    def fake_run(cmd, **kw):
        deploys.append(cmd)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()

    monkeypatch.setattr(ladder_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(verify_mod, "resolve_tagged_revision",
                        lambda tag, attempts=10: "sipp-dashboard-00042-xyz")
    monkeypatch.setattr(verify_mod, "wait_revision_ready",
                        lambda revision, attempts=30: revision == "sipp-dashboard-00042-xyz")

    res = ladder_mod.l2_tagged_revision("img@sha256:def", 123456)
    assert res.success is True
    # The REAL Cloud Run name, never the <service>-<tag> fiction the old copy
    # polled (which never exists, so every deploy reported "not Ready").
    assert res.revision == "sipp-dashboard-00042-xyz"


def test_ladder_gate_uses_the_type_ready_condition(monkeypatch):
    import tests.autonomous.tools.verify as verify_mod

    seen = []

    def fake_status(revision):
        seen.append(revision)
        return "True"

    monkeypatch.setattr(verify_mod, "revision_ready_status", fake_status)
    assert ladder_mod.gate_pre_promote_check("sipp-dashboard-00042-xyz") is True
    assert seen == ["sipp-dashboard-00042-xyz"]
