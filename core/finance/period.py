"""Reporting periods — one definition (design decision D6).

Five finance scripts each hand-rolled "which month is this?". The DSCR monitor's
version kept ``today.year`` while wrapping the month to 12, so on 2027-01-05 it
computed 2027-12, wrote DSCR 0.00 for every entity, never computed 2026-12, and
the lender pack then ranked 2027-12 as "latest" for the rest of the year.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta


def previous_period(today: date) -> tuple[int, int]:
    """``(year, month)`` of the last CLOSED month as of ``today``."""
    if today.month == 1:
        return today.year - 1, 12
    return today.year, today.month - 1


def month_end(year: int, month: int) -> date:
    if not 1 <= month <= 12:
        raise ValueError(f"month out of range: {month}")
    return date(year, month, calendar.monthrange(year, month)[1])


def is_closed(year: int, month: int, today: date) -> bool:
    """True when (year, month) is on or before the last closed month."""
    return (year, month) <= previous_period(today)


def require_closed(year: int, month: int, today: date) -> None:
    """Refuse a period that has not finished (or is in the future)."""
    if not is_closed(year, month, today):
        py, pm = previous_period(today)
        raise ValueError(
            f"period {year}-{month:02d} is not closed; latest closed period is {py}-{pm:02d}")


def period_ready(year: int, month: int, today: date | None = None,
                 lag_days: int = 1) -> bool:
    """True when every day of (year, month) can be expected to have landed.

    A month is *closed* on the 1st of the next month, but the telemetry job
    writes YESTERDAY's row at ~07:20 — so a consumer that runs at 06:30 on the
    1st sees the month minus its last day. ``lag_days`` is how long after the
    month's last day the final day's data arrives (1 = the KPI job's next-day
    write); the period is ready from ``month_end + lag_days + 1``, i.e. the
    second of the next month for the default.
    """
    today = today or date.today()
    return today > month_end(year, month) + timedelta(days=lag_days)


def trailing_months(year: int, month: int, n: int) -> list[tuple[int, int]]:
    """The ``n`` months ending at (year, month), oldest first."""
    if n < 1:
        raise ValueError("n must be >= 1")
    out = []
    y, m = year, month
    for _ in range(n):
        out.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


@dataclass(frozen=True)
class Period:
    label: str
    kind: str          # "month" | "quarter" | "year"
    start: date
    end: date


_MONTH = re.compile(r"^(\d{4})-(\d{2})$")
_QUARTER = re.compile(r"^(\d{4})-Q([1-4])$", re.I)
_YEAR = re.compile(r"^(\d{4})$")


def parse_period(text: str) -> Period:
    """``YYYY-MM`` | ``YYYY-Qn`` | ``YYYY`` -> :class:`Period`; anything else
    (``2026-13``, ``2026-Q5``) raises ``ValueError``."""
    s = (text or "").strip()
    m = _MONTH.match(s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if not 1 <= mo <= 12:
            raise ValueError(f"invalid month in period: {text!r}")
        return Period(f"{y}-{mo:02d}", "month", date(y, mo, 1), month_end(y, mo))
    m = _QUARTER.match(s)
    if m:
        y, q = int(m.group(1)), int(m.group(2))
        first = (q - 1) * 3 + 1
        return Period(f"{y}-Q{q}", "quarter", date(y, first, 1), month_end(y, first + 2))
    m = _YEAR.match(s)
    if m:
        y = int(m.group(1))
        return Period(str(y), "year", date(y, 1, 1), date(y, 12, 31))
    raise ValueError(f"unrecognised period: {text!r} (use YYYY-MM, YYYY-Qn or YYYY)")
