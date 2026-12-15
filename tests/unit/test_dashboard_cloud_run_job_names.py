"""Every launchable agent must resolve to a Cloud Run job that exists.

Found 2026-08-16 by the autonomous production loop: clicking Launch on Market
Feed in the production dashboard returned
``500 {"error": "Cloud Run trigger failed: 'market_feed'"}``. That quoted key is
a bare ``KeyError`` repr — ``_trigger_cloud_run_job`` did
``_CLOUD_RUN_JOB_NAMES[agent_key]`` with no guard.

The dict covered 10 of 27 runnable keys. Thirteen agents had a **deployed,
scheduled** ``sipp-*`` job and 500'd on every manual launch, and ``warehouse``
was mapped to ``sipp-warehouse`` while the deployed job is
``sipp-warehouse-rebuild``. Their scheduled runs worked, because Cloud Scheduler
triggers the job directly and never goes through the dashboard — so the GUI
button was the only broken path, and nothing tested it.

Root cause is this repo's recurring one: two places encoding one rule.
``infra/gcp/gcp_joblist.py`` CREATES the jobs; the dashboard kept a second,
hand-maintained copy of their names and drifted as agents were added.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "infra" / "gcp"))


@pytest.fixture(scope="module")
def state():
    from dashboard import state as _state
    return _state


@pytest.fixture(scope="module")
def joblist():
    import gcp_joblist
    return gcp_joblist


def test_every_cloud_run_agent_resolves_to_a_job_name(state, joblist):
    """No runnable ``cloud_run: true`` agent may be missing a job mapping.

    This is the assertion that would have caught market_feed before a user
    clicked it.
    """
    agents = joblist.load_agents()
    eligible = {k for k, a in agents.items() if a.get("cloud_run") is True}
    launchable = eligible & set(state._RUNNABLE_AGENTS)

    unresolved = []
    for key in sorted(launchable):
        try:
            name = state.cloud_run_job_name(key)
        except Exception as exc:
            unresolved.append(f"{key}: {type(exc).__name__}: {exc}")
            continue
        if not name:
            unresolved.append(f"{key}: resolved to empty")

    assert not unresolved, (
        "launchable cloud_run agents with no Cloud Run job name — the GUI "
        "Launch button 500s for each:\n  " + "\n  ".join(unresolved)
    )


def test_agent_job_names_match_the_pulumi_derivation(state, joblist):
    """The dashboard must not invent names the Pulumi program does not create."""
    agents = joblist.load_agents()
    mismatched = []
    for key, agent in sorted(agents.items()):
        if agent.get("cloud_run") is not True or key not in state._RUNNABLE_AGENTS:
            continue
        expected = joblist.gcp_job_name(key)
        actual = state.cloud_run_job_name(key)
        if actual != expected:
            mismatched.append(f"{key}: dashboard={actual!r} pulumi={expected!r}")
    assert not mismatched, (
        "dashboard job names disagree with infra/gcp/gcp_joblist.gcp_job_name:\n  "
        + "\n  ".join(mismatched)
    )


def test_script_jobs_use_their_deployed_names(state, joblist):
    """`warehouse`/`rag_index` are SCRIPT jobs, not agent jobs.

    Their names are not derivable from the agent key — ``warehouse`` was mapped
    to ``sipp-warehouse`` while the deployed job is ``sipp-warehouse-rebuild``,
    so the trigger 404'd and surfaced as a 500.
    """
    deployed = {name for name, *_ in joblist.SCRIPT_JOBS}
    for key in ("warehouse", "rag_index"):
        if key not in state._RUNNABLE_AGENTS:
            continue
        name = state.cloud_run_job_name(key)
        assert name in deployed, (
            f"{key} maps to {name!r}, which is not a deployed script job. "
            f"Deployed: {sorted(deployed)}"
        )


def test_job_name_rule_lives_in_core_not_infra(state):
    """The resolver must work inside the container — where infra/ DOES NOT
    EXIST (.dockerignore:32 excludes it from every image).

    Found live 2026-08-17T00:56Z, Loop 2's first GUI click: the F-4 fix
    imported gcp_joblist from infra/gcp at runtime, its unit tests passed on
    the host where that directory exists, and production answered
    `No module named 'gcp_joblist'` — works-locally-breaks-in-prod, caught
    only by clicking the button in a real browser. The rule now lives in
    core/gcp_jobs.py (baked into every image) and the deploy-time program
    imports it — same direction as gcp_joblist's existing core.config_loader
    import, and the repo's one-definition rule with the RUNTIME as owner.
    """
    import inspect
    src = inspect.getsource(state.cloud_run_job_name)
    assert "import gcp_joblist" not in src, (
        "cloud_run_job_name still imports infra/gcp/gcp_joblist, which "
        ".dockerignore excludes from the image — every GUI launch 500s in "
        "production"
    )
    assert "from core.gcp_jobs import" in src, (
        "the resolver must take the name rule from core.gcp_jobs (baked into "
        "the image)"
    )

    # Behavioral proof under container conditions: resolution must work with
    # gcp_joblist unimportable, exactly as inside the image.
    import sys as _sys
    saved = _sys.modules.get("gcp_joblist")
    _sys.modules["gcp_joblist"] = None
    try:
        assert state.cloud_run_job_name("om_weekly") == "sipp-om-manager"
    finally:
        if saved is None:
            _sys.modules.pop("gcp_joblist", None)
        else:
            _sys.modules["gcp_joblist"] = saved

    # One definition: the deploy-time program must re-export core's rule.
    import gcp_joblist
    from core.gcp_jobs import gcp_job_name as core_rule
    assert gcp_joblist.gcp_job_name is core_rule, (
        "infra/gcp/gcp_joblist.py carries its own copy of the name rule — "
        "the drift that produced F-4 in the first place"
    )


def test_an_unrunnable_key_raises_a_named_error(state):
    """A key with no Cloud Run job must say so, not raise a bare KeyError.

    ``bank_downloader`` and friends are ``cloud_run: false`` Local Services. The
    old code turned their absence into ``Cloud Run trigger failed:
    'bank_downloader'`` — a message that names the key and nothing else.
    """
    with pytest.raises(LookupError) as exc:
        state.cloud_run_job_name("bank_downloader")
    msg = str(exc.value)
    assert "bank_downloader" in msg
    assert "cloud_run" in msg.lower() or "local" in msg.lower(), (
        f"error should explain WHY there is no job, got: {msg!r}"
    )
