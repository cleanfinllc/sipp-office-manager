"""S6 — DuckDB resource limits + query watchdog on the analyst.

kimi-k3 finding B2-residual: `_get_conn` created duckdb connections with no
memory_limit/threads and no statement timeout, so a crafted or accidental
LLM-generated query could exhaust container memory or hang the request
thread. Now:

  - `_get_conn` applies `SET memory_limit` (env SIPP_DUCKDB_MEMORY_LIMIT,
    default 4GB) and `SET threads` (env SIPP_DUCKDB_THREADS, default 2)
    right after connect.
  - `_execute` arms a `threading.Timer` that calls `conn.interrupt()` after
    SIPP_DUCKDB_QUERY_TIMEOUT (default 30s) — DuckDB raises InterruptedError
    inside the executing thread, so a hung query is interrupted, not leaked.
"""
from __future__ import annotations

import duckdb
import pytest

from core.data_analyst import DataAnalyst


class _NullLLM:
    """The analyst never touches the LLM in these tests (only _get_conn/_execute)."""


def _analyst() -> DataAnalyst:
    return DataAnalyst(_NullLLM())


class TestResourceLimits:
    def test_memory_limit_and_threads_applied_from_env(self, monkeypatch):
        monkeypatch.setenv("SIPP_DUCKDB_MEMORY_LIMIT", "16MB")
        monkeypatch.setenv("SIPP_DUCKDB_THREADS", "1")
        conn = _analyst()._get_conn()
        try:
            mem = conn.execute("SELECT current_setting('memory_limit')").fetchone()[0]
            thr = conn.execute("SELECT current_setting('threads')").fetchone()[0]
        finally:
            conn.close()
        # 16MB reports in MiB (well under the 4GB default which reports in GiB)
        assert "MiB" in str(mem), f"expected a MiB-scale memory_limit, got {mem!r}"
        assert float(str(mem).split()[0]) < 32
        assert str(thr) == "1"

    def test_default_memory_limit_is_the_conservative_4gb(self):
        conn = _analyst()._get_conn()
        try:
            mem = conn.execute("SELECT current_setting('memory_limit')").fetchone()[0]
        finally:
            conn.close()
        assert "GiB" in str(mem)


class TestQueryWatchdog:
    def test_watchdog_timer_uses_env_timeout(self, monkeypatch):
        monkeypatch.setenv("SIPP_DUCKDB_QUERY_TIMEOUT", "0.25")
        captured = {}

        class _RecordingTimer:
            def __init__(self, interval, fn):
                captured["interval"] = interval
                captured["fn"] = fn

            def start(self):
                captured["started"] = True

            def cancel(self):
                captured["cancelled"] = True

        monkeypatch.setattr("core.data_analyst.threading.Timer", _RecordingTimer)
        conn = duckdb.connect()
        analyst = _analyst()
        try:
            monkeypatch.setattr(analyst, "_get_conn", lambda allowed=None, tables=None: conn)
            analyst._execute("SELECT 42")
        finally:
            conn.close()
        assert captured["interval"] == 0.25
        assert captured["started"] is True
        assert captured["cancelled"] is True

    def test_watchdog_interrupts_rather_than_hangs(self, monkeypatch):
        """The interrupt must fire even when the query itself never returns."""
        monkeypatch.setenv("SIPP_DUCKDB_QUERY_TIMEOUT", "0.01")

        class _ImmediateTimer:
            def __init__(self, interval, fn):
                self._fn = fn

            def start(self):
                self._fn()  # fire synchronously → conn.interrupt() raises

            def cancel(self):
                pass

        monkeypatch.setattr("core.data_analyst.threading.Timer", _ImmediateTimer)

        class _ExplodingConn:
            def __init__(self):
                self.closed = False

            def interrupt(self):
                raise InterruptedError("interrupted by watchdog")

            def execute(self, sql):
                raise AssertionError("the watchdog must fire before execution")

            def close(self):
                self.closed = True

        exploding = _ExplodingConn()
        analyst = _analyst()
        monkeypatch.setattr(analyst, "_get_conn", lambda allowed=None, tables=None: exploding)
        with pytest.raises(InterruptedError):
            analyst._execute("SELECT 1")
        assert exploding.closed is True, "connection must be closed on interrupt"

    def test_normal_query_still_runs_and_returns(self, monkeypatch):
        """The watchdog must be invisible to well-behaved queries."""
        monkeypatch.setenv("SIPP_DUCKDB_QUERY_TIMEOUT", "5")
        result = _analyst()._execute("SELECT 1 AS n")
        cols, rows = result
        assert cols == ["n"]
        assert rows == [(1,)]
