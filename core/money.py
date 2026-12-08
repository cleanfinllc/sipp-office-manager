"""Money and date parsing — one definition (design decision D6).

AP step 2, the AR scanners and the SunWest balance scraper each parsed these
separately and each got an edge wrong: ``"1.234,56"`` became ``1.23456``,
``"(1,234.56)"`` and ``"USD 500"`` became NULL, ``"2026-13-45"`` was stored
verbatim, an overdraft ``"-$1,234.56"`` became +1234.56, and unparseable text
became a real $0.00 balance. Both functions return ``None`` for "cannot tell" —
never a default — so callers can skip the write and flag the run.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime

_NON_NUMERIC = re.compile(r"[^0-9.,]")


def parse_amount(value) -> Decimal | None:
    """Parse a money string/number to ``Decimal`` or ``None``.

    Accepts ``$1,234.56``, ``(1,234.56)`` and ``-$5.00`` (negative), a trailing
    ``CR`` (credit, negative), ``USD 500``, European ``1.234,56``, and bare
    numbers. Returns ``None`` for empty, ``--``, ``Loading`` and the like.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return Decimal(str(value))
    text = str(value).strip()
    if not text:
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1]
    upper = text.upper().rstrip()
    if upper.endswith("CR"):
        negative, text = True, text[: len(text.rstrip()) - 2]
    elif upper.endswith("DR"):
        text = text[: len(text.rstrip()) - 2]
    if "-" in text:
        negative = True
    cleaned = _NON_NUMERIC.sub("", text)
    if not re.search(r"\d", cleaned):
        return None
    has_dot, has_comma = "." in cleaned, "," in cleaned
    if has_dot and has_comma:
        if cleaned.rfind(",") > cleaned.rfind("."):          # 1.234,56
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:                                                  # 1,234.56
            cleaned = cleaned.replace(",", "")
    elif has_comma:
        head, _, tail = cleaned.rpartition(",")
        if cleaned.count(",") == 1 and len(tail) in (1, 2):    # 1,5 / 1,50
            cleaned = f"{head}.{tail}"
        else:                                                  # 1,234 / 1,234,567
            cleaned = cleaned.replace(",", "")
    elif has_dot and cleaned.count(".") > 1:                   # 1.234.567
        cleaned = cleaned.replace(".", "")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    return -amount if negative else amount


_MONTHS = ("jan feb mar apr may jun jul aug sep oct nov dec").split()
_FORMATS = (
    "%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y",
    "%d-%b-%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y",
)


def parse_date(value, *, today: date | None = None, min_year: int = 2000,
               max_future_days: int = 366) -> date | None:
    """Parse a date string to ``date`` or ``None``.

    Rejects impossible dates (``2026-13-45``) and anything outside
    ``[min_year-01-01, today + max_future_days]`` — a mis-read two-digit year or
    OCR slip should be NULL (needs review), not a stored 2062.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    else:
        text = str(value).strip()
        if not text:
            return None
        d = None
        # ISO first (also strips a trailing time), then the table, then RFC-2822
        head = text[:10]
        for candidate in (head, text):
            for fmt in _FORMATS:
                try:
                    d = datetime.strptime(candidate, fmt).date()
                    break
                except ValueError:
                    continue
            if d:
                break
        if d is None:
            try:
                d = parsedate_to_datetime(text).date()
            except (TypeError, ValueError, IndexError):
                return None
    today = today or date.today()
    if d.year < min_year or d > today + timedelta(days=max_future_days):
        return None
    return d
