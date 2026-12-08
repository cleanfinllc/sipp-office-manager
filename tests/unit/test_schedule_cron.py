"""One reading of ``interval_minutes`` for the local scheduler and all three clouds."""
from __future__ import annotations

import pytest

from core.schedule_cron import hours_field, interval_cron, interval_fields

POLL = {"interval_minutes": 15, "minute": 7, "start_hour": 7, "end_hour": 19}


def test_the_poll_schedule_is_minute_7_every_15_between_07_and_19():
    assert interval_cron(POLL) == ("7,22,37,52", "7-19")


def test_defaults_are_all_day_from_minute_zero():
    assert interval_cron({"interval_minutes": 30}) == ("0,30", "*")


@pytest.mark.parametrize("n", [7, 0, 61, 45])
def test_an_interval_that_does_not_divide_the_hour_raises(n):
    with pytest.raises(ValueError):
        interval_fields({"interval_minutes": n})


def test_a_bad_window_raises():
    with pytest.raises(ValueError):
        interval_fields({"interval_minutes": 15, "start_hour": 20, "end_hour": 7})


def test_utc_shift_wraps_past_midnight_without_moving_a_day_field():
    # 07-19 local, +8 -> 15..27 -> 15-23 and 0-3 the next UTC day: still daily.
    assert interval_cron(POLL, 8) == ("7,22,37,52", "0-3,15-23")


def test_hours_field_compresses_runs():
    assert hours_field(list(range(24))) == "*"
    assert hours_field([7, 8, 9, 12]) == "7-9,12"
    assert hours_field([23, 24, 25]) == "0-1,23"


def test_every_consumer_agrees():
    from infra.aws.aws_joblist import cron_from_schedule as aws
    from infra.azure.joblist import cron_from_schedule as azure
    from infra.gcp.gcp_joblist import cron5_from_schedule as gcp
    from scheduler import build_trigger

    assert gcp(POLL) == "7,22,37,52 7-19 * * *"
    assert azure(POLL, 8) == "7,22,37,52 0-3,15-23 * * *"
    assert aws(POLL, 8) == "7,22,37,52 0-3,15-23 * * ? *"
    trigger = build_trigger(POLL)
    fields = {f.name: str(f) for f in trigger.fields}
    assert fields["minute"] == "7,22,37,52" and fields["hour"] == "7-19", fields


def test_the_template_config_no_longer_breaks_aws_or_azure():
    """cloud_jobs() raised ValueError on the tracked template (interval_minutes)."""
    import json
    from pathlib import Path

    from infra.aws.aws_joblist import cloud_jobs as aws_jobs
    from infra.azure.joblist import cloud_jobs as azure_jobs
    from infra.gcp.gcp_joblist import cloud_schedules as gcp_schedules

    root = Path(__file__).resolve().parents[2]
    agents = json.loads((root / "config" / "office-config.json")
                        .read_text(encoding="utf-8"))["agents"]
    assert any(j["key"] == "om_case_agent" for j in aws_jobs(agents))
    assert any(j["key"] == "om_case_agent" for j in azure_jobs(agents))
    assert any(s["key"] == "om_case_agent" for s in gcp_schedules(agents))
