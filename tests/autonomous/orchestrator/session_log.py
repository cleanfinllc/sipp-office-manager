"""Durable session event log + liveness watchdog.

Two mechanisms this loop was missing, both born from measured failures:

``SessionLog`` — one JSONL event per meaningful step, written unconditionally
under the session's artifacts directory. The only record of the 2026-08-19
run existed because the launch command happened to redirect stdout to
``/tmp/remediate.log``; launched without the redirect, a 3.5-hour session
leaves nothing behind. The artifacts directory is already per-session and
gitignored, so the log lives with the screenshots it explains.

``Heartbeat`` — a daemon thread that (a) prints a progress line every
``HEARTBEAT_SECONDS`` so a quiet loop is visibly alive, (b) raises a loud
error when no attempt has completed for ``WATCHDOG_STALL_SECONDS``, and
(c) terminates the process (exit 3) at ``WATCHDOG_KILL_SECONDS`` — the F-2
hang was found by a HUMAN reading a stalled log at 16 attempts; a loop that
stops progressing must say so and stop costing money, not idle forever.
Exit 3 is distinct from the loop's own exit codes (0 clean / 2 findings) so
a supervisor can tell "harness stalled" from "components failed".
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import structlog

from tests.autonomous.orchestrator.config import (
    HEARTBEAT_SECONDS,
    WATCHDOG_KILL_SECONDS,
    WATCHDOG_STALL_SECONDS,
)

logger = structlog.get_logger(__name__)


class SessionLog:
    """Append-only JSONL event log for one orchestrator session.

    Flushes on every event: the log's whole purpose is surviving a crash, so
    buffering it would keep exactly the events that matter most.
    """

    def __init__(self, artifacts_dir: Path | str):
        directory = Path(artifacts_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "session.jsonl"
        self._lock = threading.Lock()

    def event(self, kind: str, **fields) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            **fields,
        }
        line = json.dumps(record, separators=(",", ":"), default=str)
        try:
            with self._lock, open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as exc:  # the log must never take the session down
            logger.warning("Session log write failed", error=str(exc))


class Heartbeat:
    """Progress beacon + stall watchdog for the convergence loop.

    The loop calls ``update()`` whenever it makes progress (an attempt
    completes, a pass starts). The daemon thread reads that clock; the loop
    never has to remember to feed the watchdog separately from doing work.
    """

    def __init__(self, session_log: SessionLog | None = None,
                 heartbeat_seconds: float = HEARTBEAT_SECONDS,
                 stall_seconds: float = WATCHDOG_STALL_SECONDS,
                 kill_seconds: float = WATCHDOG_KILL_SECONDS,
                 _exit=os._exit):
        self._slog = session_log
        self._heartbeat_seconds = heartbeat_seconds
        self._stall_seconds = stall_seconds
        self._kill_seconds = kill_seconds
        self._exit = _exit
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._last_progress = time.monotonic()
        self._position: dict = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._stall_reported = False

    def update(self, **position) -> None:
        """Record forward progress and where the loop currently is."""
        with self._lock:
            self._last_progress = time.monotonic()
            self._position = position
            self._stall_reported = False

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="orchestrator-heartbeat")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ── internals ────────────────────────────────────────────────────────────

    def _run(self) -> None:
        while not self._stop.wait(self._heartbeat_seconds):
            self._tick()

    def _tick(self) -> None:
        with self._lock:
            position = dict(self._position)
            idle = time.monotonic() - self._last_progress
            elapsed = time.monotonic() - self._started
            stall_reported = self._stall_reported

        beat = {"elapsed_s": round(elapsed), "idle_s": round(idle), **position}
        if idle >= self._kill_seconds:
            logger.error("Watchdog: loop stalled past the kill budget — "
                         "terminating with exit 3", **beat)
            if self._slog:
                self._slog.event("watchdog_kill", **beat)
            self._exit(3)
            return  # only reached when _exit is a test double
        if idle >= self._stall_seconds:
            if not stall_reported:
                with self._lock:
                    self._stall_reported = True
                logger.error("Watchdog: no attempt has completed for "
                             f"{round(idle)}s — the loop may be stalled", **beat)
                if self._slog:
                    self._slog.event("watchdog_stall", **beat)
            return
        logger.info("Heartbeat", **beat)
        if self._slog:
            self._slog.event("heartbeat", **beat)
