"""Deploy-profile resolution: local runs cloud-eligible agents, cloud skips them."""
import json
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "sched", Path(__file__).resolve().parent.parent / "scheduler.py")
sched = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sched)

CLOUD_AGENT = {"name": "X", "cloud_run": True}
LOCAL_AGENT = {"name": "Y", "cloud_run": False}


def test_local_profile_runs_cloud_eligible_agents():
    profile = json.load(open("config/deploy.local.json"))
    assert sched.should_skip_agent(CLOUD_AGENT, profile) is False
    assert sched.should_skip_agent(LOCAL_AGENT, profile) is False


def test_cloud_profile_skips_cloud_eligible_agents():
    profile = json.load(open("config/deploy.cloud.json"))
    assert sched.should_skip_agent(CLOUD_AGENT, profile) is True
    assert sched.should_skip_agent(LOCAL_AGENT, profile) is False


def test_unknown_profile_defaults_safe_local(monkeypatch):
    monkeypatch.setenv("DEPLOY_PROFILE", "nonexistent")
    p = sched.load_deploy_profile()
    assert p["run_cloud_eligible_agents_locally"] is False or p["profile"] == "nonexistent"
    # explicit: unknown non-local name must NOT silently run cloud agents twice
    assert sched.should_skip_agent(CLOUD_AGENT, p) is True


def test_default_profile_is_local(monkeypatch):
    monkeypatch.delenv("DEPLOY_PROFILE", raising=False)
    p = sched.load_deploy_profile()
    assert p["profile"] == "local"
    assert sched.should_skip_agent(CLOUD_AGENT, p) is False


def test_build_trigger_monthly_and_interval_shapes():
    """Both monthly and interval schedule shapes must produce triggers — they
    were silently skipped before 2026-06-12. (market_feed used interval_minutes
    when this was written; it moved to a daily schedule on 2026-08-02, but the
    interval shape is still supported and must keep working.)"""
    assert sched.build_trigger({"monthly": True, "day": 5}) is not None
    assert sched.build_trigger({"interval_minutes": 60}) is not None
    assert sched.build_trigger({"bogus": 1}) is None


class _RecordingScheduler:
    def __init__(self):
        self.ids = []

    def add_job(self, func, trigger, **kwargs):
        self.ids.append(kwargs.get("id"))


_PLATFORM_CFG = {"agents": {}, "notifications": {"send_daily_digest": True, "digest_hour": 18}}


def test_cloud_profile_registers_no_platform_job_that_has_a_cloud_twin(monkeypatch):
    """After the W5 cutover the local scheduler still ran warehouse / OEM sync /
    KPI / KPI backfill / digest every day against production Cloud SQL, while
    Cloud Run ran the same five. Under the cloud profile none may register."""
    monkeypatch.setenv("DEPLOY_PROFILE", "cloud")
    rec = _RecordingScheduler()
    sched.register_jobs(rec, _PLATFORM_CFG)
    doubled = set(rec.ids) & set(sched.PLATFORM_CLOUD_TWINS)
    assert not doubled, f"cloud profile registered platform jobs Cloud Run also runs: {doubled}"


def test_local_profile_still_registers_every_platform_job(monkeypatch):
    monkeypatch.setenv("DEPLOY_PROFILE", "local")
    rec = _RecordingScheduler()
    sched.register_jobs(rec, _PLATFORM_CFG)
    assert set(sched.PLATFORM_CLOUD_TWINS) <= set(rec.ids)


def test_every_named_cloud_twin_is_a_real_cloud_job():
    """A twin name that is not a scheduled Cloud Run job would silently drop the
    work in a cloud deployment: the local copy is skipped and nothing replaces it."""
    import sys
    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root / "infra" / "gcp"))
    try:
        import gcp_joblist
    finally:
        sys.path.pop(0)
    scheduled = {name for name, _a, _m, _t, cron in gcp_joblist.SCRIPT_JOBS if cron}
    missing = set(sched.PLATFORM_CLOUD_TWINS.values()) - scheduled
    assert not missing, f"no scheduled Cloud Run job named {missing}"
