"""tail_logs.py --since/--until parsing (relative windows + RFC3339 markers).

The autonomous harness's telemetry.py prints RFC3339 markers; they must
round-trip into tail_logs --since/--until without the operator converting by
hand. Relative forms ('30m', '2h', '1d', '90s') keep working as before.
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("tail_logs", ROOT / "scripts" / "tail_logs.py")
tail_logs = importlib.util.module_from_spec(spec)
sys.modules["tail_logs"] = tail_logs
spec.loader.exec_module(tail_logs)  # type: ignore[union-attr]

parse_since = tail_logs._parse_since


def test_relative_window_minutes():
    d = parse_since("30m")
    assert (datetime.now(timezone.utc) - d).total_seconds() == pytest.approx(1800, abs=60)


def test_relative_window_hours_and_seconds():
    assert (datetime.now(timezone.utc) - parse_since("2h")).total_seconds() == pytest.approx(7200, abs=60)
    assert (datetime.now(timezone.utc) - parse_since("90s")).total_seconds() == pytest.approx(90, abs=5)


def test_absolute_rfc3339_zulu_marker():
    d = parse_since("2026-08-15T12:00:00Z")
    assert d == datetime(2026, 8, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_absolute_iso_with_offset():
    d = parse_since("2026-08-15T12:00:00+02:00")
    assert d == datetime(2026, 8, 15, 10, 0, 0, tzinfo=timezone.utc)


def test_bad_value_exits():
    with pytest.raises(SystemExit):
        parse_since("not-a-window")
