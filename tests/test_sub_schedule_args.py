"""Test that sub_schedule args are read explicitly from config (no string-matching)."""
import json
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "sched", Path(__file__).resolve().parent.parent / "scheduler.py")
sched = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sched)


def _make_test_scheduler():
    """Create a minimal mock scheduler that records add_job calls."""
    class MockScheduler:
        def __init__(self):
            self.jobs = []

        def add_job(self, func, trigger, **kwargs):
            self.jobs.append({
                "id": kwargs.get("id"),
                "name": kwargs.get("name"),
                "func": func,
            })

    return MockScheduler()


def test_sub_schedule_args_read_from_config():
    """Sub-schedule args must come from config['args'], not string-matching on script."""
    cfg = json.load(open(Path(__file__).resolve().parent.parent / "config" / "office-config.json"))

    # Build a config with only the om_manager agent (which has sub_schedules)
    test_cfg = {
        "agents": {"om_manager": cfg["agents"]["om_manager"]},
        "notifications": {},
    }

    mock_sched = _make_test_scheduler()
    sched.register_jobs(mock_sched, test_cfg)

    # Find the sub-schedule jobs (om_manager_sub0, om_manager_sub1)
    sub_jobs = [j for j in mock_sched.jobs if "_sub" in j["id"]]
    assert len(sub_jobs) >= 2, f"Expected ≥2 sub-schedule jobs, got {len(sub_jobs)}"

    # The weekly report sub should have --weekly-report in its func name.
    # make_job strips leading dashes from args to build the suffix.
    weekly_job = next(j for j in sub_jobs if "Weekly" in j["name"])
    assert "weekly-report" in weekly_job["func"].__name__, (
        f"Weekly report job should have --weekly-report arg, got {weekly_job['func'].__name__}"
    )

    # The thread monitor sub should have --monitor-threads in its func name.
    thread_job = next(j for j in sub_jobs if "thread" in j["name"].lower())
    assert "monitor-threads" in thread_job["func"].__name__, (
        f"Thread monitor job should have --monitor-threads arg, got {thread_job['func'].__name__}"
    )


def test_sub_schedule_without_args_defaults_empty():
    """A sub_schedule without an 'args' key should produce no extra args."""
    test_cfg = {
        "agents": {
            "test_agent": {
                "name": "Test Agent",
                "schedule": {"daily": True, "hour": 6},
                "sub_schedules": [
                    {
                        "script": "scripts/some-other-script.py",
                        "daily": True,
                        "hour": 12,
                        "description": "Sub without args key",
                    }
                ],
            }
        },
        "notifications": {},
    }

    mock_sched = _make_test_scheduler()
    sched.register_jobs(mock_sched, test_cfg)

    sub_jobs = [j for j in mock_sched.jobs if "_sub" in j["id"]]
    assert len(sub_jobs) == 1
    # The func name should end with "main" (default suffix for empty extra_args)
    assert sub_jobs[0]["func"].__name__.endswith("_main"), (
        f"Sub without args should have 'main' suffix, got {sub_jobs[0]['func'].__name__}"
    )