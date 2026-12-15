"""
core/ae_query_log.py — Persistence for AE Live queries.

core/ae_analyst.py's LangGraph ReAct agent already computes a tool_trace
(the sequence of PowerTrack MCP / local tool calls it made to answer a
question) but no caller (CLI cmd_ae, dashboard /api/chat) ever persisted it —
AE Live never creates a `runs` row and bypasses Supervisor entirely, so the
trace was simply discarded. This module is the sole writer for ae_query_log.

Deliberately not a runs/llm_audit_log FK: a conversational Q&A with an
embedded tool-call sequence isn't shaped like a subprocess agent run, so it
gets its own table rather than being forced into one built for the other shape.

Secrets are redacted before persistence (see core/llm_audit._redact) so the
audit trail never stores credentials that happened to appear in a question,
answer or tool trace.
"""
from __future__ import annotations

import json
import structlog
from datetime import datetime

from db.connection import get_connection, is_unavailable_error
from core.llm_audit import _redact

logger = structlog.get_logger(__name__)

QUESTION_MAX_CHARS = 2000
ANSWER_MAX_CHARS = 4000
TOOL_TRACE_MAX_CHARS = 8000


def log_ae_query(
    question: str,
    answer: str | None,
    tool_trace: list | None,
    allowed_llcs,
    model: str | None,
    source: str,
    duration_ms: int | None,
    error: str | None = None,
) -> int | None:
    """Insert one ae_query_log row. Never raises.

    source: 'cli' | 'dashboard_chat'
    allowed_llcs: an iterable of LLC names for an RBAC-scoped session, or
    None for an unscoped/full-access session (stored as SQL NULL).
    """
    trace_json = json.dumps(tool_trace or [])
    # None means full/unscoped access; a set (even empty) is a real RBAC scope
    # and must be distinguished from "unscoped" — `if allowed_llcs` would treat
    # an empty-but-scoped set (zero entitled portfolios) as full access.
    allowed_json = json.dumps(sorted(allowed_llcs)) if allowed_llcs is not None else None
    # Redact credentials before persistence (same policy as llm_audit_log).
    question = _redact(question or "") or ""
    answer = _redact(answer)
    trace_json = _redact(trace_json) or ""
    try:
        with get_connection("office_manager") as conn:
            cur = conn.execute(
                """INSERT INTO ae_query_log
                   (question, answer, tool_trace, allowed_llcs, model, source,
                    duration_ms, error, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   RETURNING id""",
                (
                    question[:QUESTION_MAX_CHARS],
                    answer[:ANSWER_MAX_CHARS] if answer else answer,
                    trace_json[:TOOL_TRACE_MAX_CHARS],
                    allowed_json,
                    model,
                    source,
                    duration_ms,
                    error,
                    datetime.now().isoformat(),
                ),
            )
            row = cur.fetchone()
            return row["id"] if row else None
    except Exception as exc:
        # No database up is routine on a workstation and this write is
        # best-effort; a broken statement is a defect and stays loud.
        if is_unavailable_error(exc):
            logger.warning(
                "ae_query_log skipped (source=%s): no database available (%s)",
                source, exc.__class__.__name__,
            )
        else:
            logger.exception("log_ae_query failed (source=%s)", source)
        return None
