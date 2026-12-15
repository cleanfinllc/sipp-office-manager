"""
SIPP Office Manager — Run History
==================================
Tracks every agent run: start time, duration, status, Gemini review, stdout.
Powers the dashboard and provides audit trail.

Uses db/connection.py for Cloud SQL PostgreSQL connections.
"""

from __future__ import annotations

import json
import structlog
import os
import sys
import threading
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core.proc import DEFAULT_AGENT_TIMEOUT, current_trigger
from db.connection import get_connection

logger = structlog.get_logger(__name__)

ORPHAN_REAP_AGE_SECS = DEFAULT_AGENT_TIMEOUT + 900
ORPHAN_REAP_INTERVAL_SECS = 300

_reaper_lock = threading.Lock()
_reaper_thread: threading.Thread | None = None


def start_orphan_reaper(history: "RunHistory", interval: int = ORPHAN_REAP_INTERVAL_SECS):
    """Start (once per process) a daemon thread calling ``reap_stale_runs``."""
    global _reaper_thread
    with _reaper_lock:
        if _reaper_thread is not None and _reaper_thread.is_alive():
            return _reaper_thread
        stop = threading.Event()

        def _loop():
            while not stop.wait(interval):
                try:
                    history.reap_stale_runs()
                except Exception as exc:
                    logger.warning("orphan reaper failed: %s", exc)

        _reaper_thread = threading.Thread(target=_loop, name="run-reaper", daemon=True)
        _reaper_thread.stop_event = stop  # type: ignore[attr-defined]
        _reaper_thread.start()
        return _reaper_thread


class RunHistory:
    """Database-backed run history for the office manager."""

    def __init__(self):
        """Initialize run history."""
        self._module = "office_manager"

    def _connect(self):
        """Get a PostgreSQL connection via db.connection."""
        return get_connection(self._module)

    # ── Writing ────────────────────────────────────────────────────────────────

    def start_run(self, agent_key: str, agent_name: str,
                  args: list = None, triggered_by: str | None = None,
                  intent: str = "") -> int:
        """Insert a new run record and return its ID.

        ``args`` is the full argv handed to the agent (flags AND values), not
        just flag names. ``triggered_by`` defaults to ``SIPP_TRIGGER``
        (scheduler / cloud_scheduler / dashboard), else ``cli``.
        """
        triggered_by = triggered_by or current_trigger()
        conn = self._connect()
        try:
            # code_version pins the run to the image that produced it, so a
            # failure from a stale container identifies itself instead of
            # looking like a live bug (see core/build_info.py, run #902).
            try:
                from core.build_info import code_version
                version = code_version()
            except Exception:
                version = "unknown"
            cur = conn.execute(
                """INSERT INTO runs
                   (agent_key, agent_name, triggered_by, intent, args, started_at,
                    status, code_version)
                   VALUES (?, ?, ?, ?, ?, ?, 'running', ?)
                   RETURNING id""",
                (agent_key, agent_name, triggered_by, intent,
                 json.dumps(args or []), datetime.now().isoformat(), version)
            )
            last_id = cur.fetchone()["id"]
            conn.commit()
            return last_id
        finally:
            conn.close()

    def finish_run(self, run_id: int, returncode: int,
                   stdout: str, stderr: str, duration_secs: float):
        """Mark a run as finished with raw output."""
        status = "success" if returncode == 0 else "failure"
        conn = self._connect()
        try:
            conn.execute(
                """UPDATE runs SET
                   finished_at=?, duration_secs=?, returncode=?,
                   status=?, stdout_tail=?, stderr_tail=?
                   WHERE id=?""",
                (datetime.now().isoformat(), duration_secs, returncode,
                 status,
                 # 8000, not 2000/500. Run #1895's whole stored record was 516
                 # characters — stdout is nearly empty and the useful structlog
                 # lines go to stderr, which was cut to 500. The supervisor
                 # itself complained the output was truncated. `runs.*_tail`
                 # are TEXT, so this is not a schema change;
                 # core/exit_contract.py keeps its own smaller slices for the
                 # LLM overlay.
                 stdout[-8000:] if stdout else "",
                 stderr[-8000:] if stderr else "",
                 run_id)
            )
            conn.commit()
        finally:
            conn.close()

    def running_run(self, agent_key: str, window_secs: int = DEFAULT_AGENT_TIMEOUT) -> dict | None:
        """The newest run of *agent_key* still ``running`` and started within
        *window_secs*, or None.

        Bounded by the window on purpose: a run stranded by a dead process
        stays ``running`` until the reaper closes it, and must not lock the
        agent out meanwhile (same reasoning as ``_ap_fetch_running_run``).
        """
        cutoff = (datetime.now() - timedelta(seconds=window_secs)).isoformat()
        conn = self._connect()
        try:
            row = conn.execute(
                """SELECT * FROM runs
                   WHERE agent_key=? AND status='running' AND started_at > ?
                   ORDER BY id DESC LIMIT 1""",
                (agent_key, cutoff),
            ).fetchone()
            return self._row_to_dict(row) if row else None
        finally:
            conn.close()

    def reap_orphaned_runs(self, max_age_seconds: int = 21600) -> int:
        """Close out runs left at 'running' by a process that no longer exists.

        A run row is created before the agent starts and updated when it ends, so
        anything that kills the owning process mid-run — a container rebuild, a
        crash, a host reboot — strands the row at 'running' forever. The
        dashboard then shows an agent that appears to be executing when no such
        process exists anywhere. Job #951 sat that way after the dashboard image
        was rebuilt 10 minutes into an AP Checker run.

        The age threshold matters: office_manager.py and the scheduler create
        'running' rows too, so the dashboard cannot assume every one of them is
        its own. Six hours is far beyond the longest real agent run (~10 min)
        and cannot race a live one.

        Returns the number of rows closed.
        """
        cutoff = (datetime.now() - timedelta(seconds=max_age_seconds)).isoformat()
        conn = self._connect()
        try:
            cur = conn.execute(
                """UPDATE runs SET
                   finished_at=?, returncode=-1, status='failure',
                   stderr_tail=?
                   WHERE status='running' AND started_at < ?
                   RETURNING id""",
                (datetime.now().isoformat(),
                 "Orphaned: no process was still running this agent. The owning "
                 "process died before it could record a result (container rebuild, "
                 "crash or reboot).",
                 cutoff),
            )
            reaped = [r["id"] for r in cur.fetchall()]
            conn.commit()
            if reaped:
                logger.warning("Closed %d orphaned run(s): %s", len(reaped), reaped)
            return len(reaped)
        finally:
            conn.close()

    def reap_stale_runs(self) -> int:
        """Timer-driven reap. Every agent is bounded by SIPP_AGENT_TIMEOUT
        (<= one hour), so a row still ``running`` past that plus a margin has no
        process behind it. The start-up reap's six hours left a platform-killed
        run showing as executing for the rest of the day."""
        return self.reap_orphaned_runs(max_age_seconds=ORPHAN_REAP_AGE_SECS)

    def update_review(self, run_id: int, review: dict):
        """Write LLM/rule-engine review results into the run record."""
        conn = self._connect()
        try:
            conn.execute(
                """UPDATE runs SET
                   status=?, headline=?, key_findings=?, action_required=?,
                   action_items=?, risk_level=?, full_summary=?, reviewed_by=?
                   WHERE id=?""",
                (review.get("status", "success"),
                 review.get("headline", ""),
                 json.dumps(review.get("key_findings", [])),
                 1 if review.get("action_required") else 0,
                 json.dumps(review.get("action_items", [])),
                 review.get("risk_level", "low"),
                 review.get("full_summary", ""),
                 review.get("reviewed_by", ""),
                 run_id)
            )
            conn.commit()
        finally:
            conn.close()

    # Column name for the LLM model field — detect 'ollama_model' vs 'llm_model'.
    _llm_model_col: str | None = None
    _ALLOWED_MODEL_COLS = frozenset({"llm_model", "ollama_model"})

    def _get_llm_model_col(self) -> str:
        """Detect whether the routing_log table uses 'ollama_model' or 'llm_model'."""
        if self._llm_model_col is not None:
            return self._llm_model_col

        for candidate in ("llm_model", "ollama_model"):
            try:
                with self._connect() as conn:
                    conn.execute(f"SELECT {candidate} FROM routing_log LIMIT 0")
                RunHistory._llm_model_col = candidate
                return candidate
            except Exception:
                pass

        RunHistory._llm_model_col = "llm_model"
        return "llm_model"

    def log_routing(self, user_request: str, model: str, routed_to: list,
                    confidence: float, source: str, reasoning: str) -> int | None:
        """Insert a routing_log row and return its id (for llm_audit_log linkage)."""
        col = self._get_llm_model_col()
        # Whitelist: only known column names can appear in the query.
        if col not in self._ALLOWED_MODEL_COLS:
            col = "llm_model"
        with self._connect() as conn:
            cur = conn.execute(
                f"""INSERT INTO routing_log
                   (logged_at, user_request, "{col}", routed_to, confidence, source, reasoning)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   RETURNING id""",
                (datetime.now().isoformat(), user_request, model,
                 json.dumps(routed_to), confidence, source, reasoning)
            )
            row = cur.fetchone()
            return row["id"] if row else None

    def delete_run(self, run_id: int) -> bool:
        """Delete a run record by ID. Returns True if a row was deleted."""
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    # ── Reading ────────────────────────────────────────────────────────────────

    def get_recent_runs(self, limit: int = 50) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    def get_runs_for_agent(self, agent_key: str, limit: int = 20) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM runs WHERE agent_key=? ORDER BY started_at DESC LIMIT ?",
                (agent_key, limit)
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    def get_last_run(self, agent_key: str) -> dict | None:
        runs = self.get_runs_for_agent(agent_key, limit=1)
        return runs[0] if runs else None

    def get_run(self, run_id: int) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            return self._row_to_dict(row) if row else None
        finally:
            conn.close()

    def get_stats(self) -> dict:
        """Return aggregate statistics for the dashboard."""
        conn = self._connect()
        try:
            total = conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"]
            success = conn.execute(
                "SELECT COUNT(*) AS n FROM runs WHERE status='success'"
            ).fetchone()["n"]
            failures = conn.execute(
                "SELECT COUNT(*) AS n FROM runs WHERE status='failure'"
            ).fetchone()["n"]
            action_needed = conn.execute(
                "SELECT COUNT(*) AS n FROM runs WHERE action_required=1 AND status!='running'"
            ).fetchone()["n"]
            agent_summary = conn.execute(
                """SELECT agent_key, agent_name,
                          COUNT(*) as total_runs,
                          MAX(started_at) as last_run,
                          SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) as successes
                   FROM runs GROUP BY agent_key, agent_name ORDER BY last_run DESC"""
            ).fetchall()

        finally:
            conn.close()

        return {
            "total_runs": total,
            "successes": success,
            "failures": failures,
            "action_needed": action_needed,
            "success_rate": round(success / total * 100, 1) if total > 0 else 0,
            "agents": [dict(r) for r in agent_summary]
        }

    def _row_to_dict(self, row) -> dict:
        d = dict(row)
        for field in ("key_findings", "action_items", "args"):
            if d.get(field):
                try:
                    d[field] = json.loads(d[field])
                except Exception:
                    d[field] = []
        return d