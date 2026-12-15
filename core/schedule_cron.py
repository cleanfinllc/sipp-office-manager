"""One reading of an ``interval_minutes`` schedule, shared by every scheduler.

``office-config.json`` agents can say ``{"interval_minutes": 15, "minute": 7,
"start_hour": 7, "end_hour": 19}``. Four consumers interpret a schedule object
(the local APScheduler, and the GCP / AWS / Azure joblists) and they disagreed:
the local one ran it around the clock, GCP hard-coded a separate entry, and AWS
and Azure raised on the template config. This module is the single definition.

An interval is representable as cron only when it divides the hour evenly
(``*/15``); anything else (7 minutes) cannot be written as a wall-clock cron and
raises, so a cloud derivation never silently fires at a different cadence.
"""
from __future__ import annotations


def interval_fields(schedule: dict) -> tuple[str, list[int]]:
    """``(minute_field, hours)`` for an ``interval_minutes`` schedule.

    ``minute`` anchors the cadence (7 with a 15-minute interval gives
    7,22,37,52, a minute no other job uses). ``start_hour``/``end_hour`` bound
    the window, inclusive, in LOCAL wall-clock hours (default: all day).
    """
    n = int(schedule["interval_minutes"])
    if n < 1 or n > 60 or 60 % n:
        raise ValueError(
            f"interval_minutes {n} does not divide 60, so it has no wall-clock "
            "cron equivalent; use 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30 or 60, "
            "or mark the agent manual.")
    anchor = int(schedule.get("minute", 0)) % n
    minutes = ",".join(str(m) for m in range(anchor, 60, n))
    start = int(schedule.get("start_hour", 0))
    end = int(schedule.get("end_hour", 23))
    if not 0 <= start <= end <= 23:
        raise ValueError(f"start_hour/end_hour must satisfy 0 <= start <= end <= 23, "
                         f"got {start}/{end}")
    return minutes, list(range(start, end + 1))


def hours_field(hours: list[int]) -> str:
    """Compress hours to a cron field: ``*``, ``7-19`` or ``0-3,15-23``."""
    hours = sorted({h % 24 for h in hours})
    if len(hours) == 24:
        return "*"
    runs: list[tuple[int, int]] = []
    for h in hours:
        if runs and h == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], h)
        else:
            runs.append((h, h))
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def interval_cron(schedule: dict, utc_offset_hours: int = 0) -> tuple[str, str]:
    """``(minute_field, hour_field)``, hours shifted by ``utc_offset_hours``.

    A shift may wrap past midnight; that is safe here because an interval
    schedule runs EVERY day, so no day-of-week / day-of-month field moves.
    """
    minutes, hours = interval_fields(schedule)
    return minutes, hours_field([h + utc_offset_hours for h in hours])
