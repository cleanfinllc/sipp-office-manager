"""Persistence for the orchestrator's OWN bookkeeping (office_manager_db).

``orchestrator_turns`` records what each turn looked at and said;
``orchestrator_actions`` records every proposal and its decision. This module
writes those two tables and nothing else — business tables are written only
by ``executor.py`` (pinned by ``tests/unit/test_orchestrator_write_ratchet.py``).
"""
from __future__ import annotations

import json
from typing import Any

PENDING = ("proposed", "approving")


def _j(value: Any) -> str | None:
    return None if value is None else json.dumps(value, default=str)


def record_turn(conn, *, session_id: str, actor: str, message: str, intent: str,
                recipe: str, params: dict, answer: str, sources: list, tool_trace: list,
                observed: dict, usage: dict, status: str = "ok", error: str = "") -> int:
    row = conn.execute(
        "INSERT INTO orchestrator_turns (session_id, actor, message, intent, recipe, params, "
        "answer, sources, tool_trace, observed, prompt_tokens, output_tokens, thought_tokens, "
        "status, error) VALUES (?,?,?,?,?,?::jsonb,?,?::jsonb,?::jsonb,?::jsonb,?,?,?,?,?) "
        "RETURNING turn_id",
        (session_id, actor, message, intent, recipe, _j(params), answer, _j(sources),
         _j(tool_trace), _j(observed), usage.get("prompt_tokens"), usage.get("output_tokens"),
         usage.get("thought_tokens"), status, error or None)).fetchone()
    return int(row["turn_id"])


def recent_turns(conn, session_id: str, limit: int = 3) -> list[dict]:
    rows = conn.execute(
        "SELECT turn_id, message, recipe, params, observed, created_at FROM orchestrator_turns "
        "WHERE session_id = ? ORDER BY turn_id DESC LIMIT ?", (session_id, int(limit))).fetchall()
    return [dict(r) for r in reversed(rows)]


def pending_keys(conn) -> set[tuple[str, str]]:
    rows = conn.execute(
        "SELECT action, args_hash FROM orchestrator_actions WHERE status IN (?, ?)",
        PENDING).fetchall()
    return {(r["action"], r["args_hash"]) for r in rows}


def record_action(conn, *, turn_id: int | None, session_id: str, decision,
                  observed: dict, proposed_by: str) -> int:
    if not decision.allowed:
        status = "blocked"
    else:
        status = "proposed" if decision.mode == "propose" else "shadow"
    row = conn.execute(
        "INSERT INTO orchestrator_actions (turn_id, session_id, action, args, args_hash, label, "
        "rationale, mode, status, blocked_reason, observed, proposed_by) "
        "VALUES (?,?,?,?::jsonb,?,?,?,?,?,?,?::jsonb,?) RETURNING action_id",
        (turn_id, session_id, decision.action, _j(decision.args), decision.args_hash,
         decision.label, decision.rationale, decision.mode, status,
         decision.blocked_reason or None, _j(observed), proposed_by)).fetchone()
    return int(row["action_id"])


def get_action(conn, action_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM orchestrator_actions WHERE action_id = ?",
                       (int(action_id),)).fetchone()
    return dict(row) if row else None


def claim(conn, action_id: int, actor: str) -> dict | None:
    """Atomically take a proposed action for execution; None if someone else
    already decided it (or it was never approvable)."""
    row = conn.execute(
        "UPDATE orchestrator_actions SET status = 'approving', decided_by = ?, "
        "decided_at = NOW() WHERE action_id = ? AND status = 'proposed' RETURNING *",
        (actor, int(action_id))).fetchone()
    conn.commit()
    return dict(row) if row else None


def finish(conn, action_id: int, *, status: str, result: dict) -> None:
    conn.execute(
        "UPDATE orchestrator_actions SET status = ?, result = ?::jsonb, "
        "executed_at = CASE WHEN ? = 'executed' THEN NOW() ELSE executed_at END "
        "WHERE action_id = ?", (status, _j(result), status, int(action_id)))
    conn.commit()


def reject(conn, action_id: int, actor: str) -> bool:
    row = conn.execute(
        "UPDATE orchestrator_actions SET status = 'rejected', decided_by = ?, "
        "decided_at = NOW() WHERE action_id = ? AND status = 'proposed' RETURNING action_id",
        (actor, int(action_id))).fetchone()
    conn.commit()
    return row is not None


def actions_for_turn(conn, turn_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM orchestrator_actions WHERE turn_id = ? ORDER BY action_id",
        (int(turn_id),)).fetchall()]
