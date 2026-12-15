"""RAG learning layer — the autonomous loop's memory across sessions.

Built on the EXISTING store. ``rag_documents`` + ``core/vector_store.PGVectorStore``
already provide embed / upsert / scoped search, and this module adds document
types and the read/write helpers for them. There is no second vector store and
no second embedder — same rule as ``core/inverter_names.py``, ``core/gcp_jobs.py``
and ``CRITICAL_CHECKS``: one definition, the readers import it.

Three new doc types, all on the same table:

``autotest_finding``
    What a past orchestrator session found, and **what it turned out to be**.
    This is the thing that makes the loop improve: session N+1 retrieves
    session N's outcome, so a symptom already shown to be a documented cold
    start does not get re-litigated, and one already shown to be a real defect
    is recognised on sight.

``autotest_precedent``
    CLAUDE.md / OPEN_WORK.md items that are deliberate pauses awaiting a human
    decision. AGENT_PROTOCOL's Stage-3 "precedent" check is currently a grep an
    agent may or may not run; indexed here it becomes a retrieval the decision
    engine gets for free on every attempt.

``human_journey``
    Aggregated from ``dashboard_usage`` — the endpoints and tabs people
    actually use, and the errors they actually hit. A 500 a real person met is
    a defect with a witness; a scenario nobody would have run is a hypothesis.

**Scope: these rows are never global.** ``scope_key`` is ``'*'`` (full-access
callers only), never ``NULL``. NULL in this store means *deliberately shared
with every scoped user* — and a finding's content carries production paths,
site names and error text. Writing operational knowledge as NULL would push
tenant data into a scoped user's prompt, which is the exact defect migration
0014 exists to close. ``_ASSERT_SCOPE`` keeps it from drifting.

**Retrieved knowledge informs; it never decides.** Nothing here can clear a
verdict. The decision engine's clamp (`decision._clamp`) still holds over
anything retrieved, so a stored "this was benign last time" is context for the
model, not a bypass around the rule engine. A memory that could auto-pass a red
would be a weakened check with a longer half-life than the usual kind, because
it would persist across sessions.

Every function degrades to ``[]`` / ``None`` when pgvector or the database is
unavailable — same contract as ``core/rag_retriever.py``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import structlog

logger = structlog.get_logger(__name__)

DOC_FINDING = "autotest_finding"
DOC_PRECEDENT = "autotest_precedent"
DOC_JOURNEY = "human_journey"

LEARNING_DOC_TYPES = (DOC_FINDING, DOC_PRECEDENT, DOC_JOURNEY)

# Operational knowledge is full-access-only. See the module docstring.
_ASSERT_SCOPE = "*"

# Outcomes a finding can resolve to. `unknown` is a real state and must stay
# distinguishable from `benign` — "we never determined this" and "we determined
# this was fine" are the two things a memory must never conflate.
OUTCOMES = ("unknown", "benign", "transient", "real_defect", "fixed", "deliberate_pause")


def _store():
    try:
        from core.vector_store import get_vector_store
        store = get_vector_store()
        return store if store.is_available() else None
    except Exception:
        return None


# ── Write side: the loop teaches the store ───────────────────────────────────

def record_finding(scenario_id: str, signature: str, symptom: str,
                   outcome: str = "unknown", severity: str = "medium",
                   revision: str = "", session_id: str = "",
                   decision_action: str = "", rationale: str = "",
                   suspect_files: list[str] | None = None) -> int | None:
    """Remember one finding and what it turned out to be. Returns the row id.

    ``signature`` is ``decision.finding_signature()`` output — the stable
    identity the convergence loop already diffs on, so a memory can be matched
    to a live finding exactly as well as semantically.
    """
    store = _store()
    if store is None:
        return None
    if outcome not in OUTCOMES:
        outcome = "unknown"
    content = (
        f"Scenario {scenario_id}: {symptom}\n"
        f"Outcome: {outcome}. Severity: {severity}. "
        f"Decision: {decision_action or 'n/a'}.\n"
        f"{rationale}".strip()
    )
    return store.upsert(
        DOC_FINDING, content,
        metadata={
            "scenario_id": scenario_id,
            "signature": signature,
            "outcome": outcome,
            "severity": severity,
            "revision": revision,
            "session_id": session_id,
            "decision_action": decision_action,
            "suspect_files": suspect_files or [],
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        },
        scope_key=_ASSERT_SCOPE,
    )


def record_precedent(title: str, body: str, source: str) -> int | None:
    """Index a documented deliberate pause so Stage-3 precedent is retrievable."""
    store = _store()
    if store is None:
        return None
    return store.upsert(
        DOC_PRECEDENT, f"{title}\n{body}".strip(),
        metadata={"title": title, "source": source,
                  "recorded_at": datetime.now(timezone.utc).isoformat()},
        scope_key=_ASSERT_SCOPE,
    )


def record_human_journeys(days: int = 30, top_n: int = 25) -> int:
    """Aggregate ``dashboard_usage`` into retrievable journey documents.

    Returns the number of documents written. Aggregates rather than mirroring
    rows: one document per (path, tab) with hit counts and error rate is what
    a model can act on, and it keeps per-request data out of the vector store.
    """
    store = _store()
    if store is None:
        return 0
    try:
        from core.usage_tracker import error_paths, top_paths
    except Exception:
        return 0

    written = 0
    for row in top_paths(days=days, limit=top_n):
        hits = int(row.get("hits") or 0)
        errors = int(row.get("errors") or 0)
        content = (
            f"Humans use {row.get('path')} (tab: {row.get('tab') or 'none'}): "
            f"{hits} hits from {row.get('users')} distinct user(s) in the last "
            f"{days} days, {errors} error response(s), "
            f"avg {row.get('avg_ms') or '?'} ms."
        )
        if store.upsert(DOC_JOURNEY, content, metadata={
            "kind": "usage", "path": row.get("path"), "tab": row.get("tab"),
            "hits": hits, "errors": errors, "days": days,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }, scope_key=_ASSERT_SCOPE):
            written += 1

    for row in error_paths(days=days):
        content = (
            f"A human hit HTTP {row.get('status')} on {row.get('path')} "
            f"(tab: {row.get('tab') or 'none'}) {row.get('hits')} time(s), "
            f"affecting {row.get('users')} user(s). This is a defect with a "
            f"witness, not a hypothesis — prioritise it."
        )
        if store.upsert(DOC_JOURNEY, content, metadata={
            "kind": "error", "path": row.get("path"), "tab": row.get("tab"),
            "status": row.get("status"), "hits": int(row.get("hits") or 0),
            "days": days,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }, scope_key=_ASSERT_SCOPE):
            written += 1
    return written


# ── Read side: the store informs the loop ────────────────────────────────────

def recall_findings(symptom: str, k: int = 3) -> list[dict]:
    """Past findings semantically close to a live symptom."""
    return _search(DOC_FINDING, symptom, k)


def recall_precedents(symptom: str, k: int = 3) -> list[dict]:
    """Documented deliberate pauses close to a live symptom."""
    return _search(DOC_PRECEDENT, symptom, k)


def recall_journeys(query: str, k: int = 5) -> list[dict]:
    """Human-usage documents close to a query."""
    return _search(DOC_JOURNEY, query, k)


def _search(doc_type: str, query: str, k: int) -> list[dict]:
    store = _store()
    if store is None or not (query or "").strip():
        return []
    try:
        # Full-access scope: these rows are '*', and search() applies no scope
        # filter for a full-access caller (scope_key=None), which is what the
        # orchestrator is. A scoped caller passing its own key sees none of
        # them, which is the intended isolation.
        return store.search(query, doc_type, k, scope_key=None)
    except Exception as exc:
        logger.debug("rag_learning search skipped", doc_type=doc_type, error=str(exc))
        return []


def prior_outcome(signature: str) -> dict | None:
    """The most recent recorded outcome for an EXACT finding signature.

    Exact-match lookup, deliberately not semantic: the convergence loop already
    diffs on this signature, so "have we resolved this precise finding before?"
    deserves an exact answer. Semantic recall is `recall_findings`, and the two
    answer different questions — conflating them is how a near-miss memory ends
    up applied to a different defect.
    """
    if not (signature or "").strip():
        return None
    try:
        from db.connection import get_connection
        conn = get_connection("office_manager")
        try:
            cur = conn.execute(
                "SELECT content, metadata FROM rag_documents "
                " WHERE doc_type = ? AND metadata->>'signature' = ? "
                " ORDER BY created_at DESC LIMIT 1",
                (DOC_FINDING, signature),
            )
            row = cur.fetchone()
        finally:
            conn.close()
        if not row:
            return None
        meta = row["metadata"]
        if not isinstance(meta, dict):
            meta = json.loads(meta or "{}")
        return {"content": row["content"], "metadata": meta}
    except Exception as exc:
        logger.debug("prior_outcome skipped", error=str(exc))
        return None


def context_block(symptom: str, signature: str = "", max_chars: int = 1500) -> str:
    """Retrieved context for one live symptom, formatted for an LLM prompt.

    Returns "" when nothing is known — an empty block, never a fabricated
    reassurance. The caller must be able to tell "we have no memory of this"
    apart from "we remember this was fine".
    """
    parts: list[str] = []

    exact = prior_outcome(signature) if signature else None
    if exact:
        meta = exact.get("metadata", {})
        parts.append(
            f"EXACT PRIOR MATCH for this finding signature — previously "
            f"resolved as '{meta.get('outcome', 'unknown')}' in session "
            f"{meta.get('session_id') or '?'}: {exact['content']}"
        )

    for hit in recall_findings(symptom, k=2):
        meta = hit.get("metadata", {})
        parts.append(
            f"Similar past finding (score {hit.get('score', 0):.2f}, outcome "
            f"'{meta.get('outcome', 'unknown')}'): {hit.get('content', '')}"
        )

    for hit in recall_precedents(symptom, k=2):
        parts.append(
            f"Documented precedent — a deliberate pause, NOT a defect to patch "
            f"(score {hit.get('score', 0):.2f}): {hit.get('content', '')}"
        )

    for hit in recall_journeys(symptom, k=2):
        parts.append(f"Human usage: {hit.get('content', '')}")

    if not parts:
        return ""
    block = "\n".join(f"- {p}" for p in parts)
    if len(block) > max_chars:
        block = block[:max_chars] + "…[truncated]"
    return (
        "RETRIEVED CONTEXT from past sessions and real human usage. This is "
        "evidence to weigh, NOT authority: a prior 'benign' does not clear a "
        "current failing verdict.\n" + block
    )
