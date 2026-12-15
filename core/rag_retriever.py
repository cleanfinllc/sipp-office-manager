"""Domain-specific RAG retrieval helpers for the three orchestrator modes.

All calls are wrapped in try/except and return [] silently if pgvector is
unavailable — graceful degradation with zero user impact.
"""
from __future__ import annotations

import structlog

logger = structlog.get_logger(__name__)

def retrieve_similar_queries(question: str, k: int = 2,
                             scope_key: str | None = None) -> list[dict]:
    """Return up to *k* past (question, SQL) pairs similar to *question*.

    scope_key (S1): caller's stored scope (see vector_store.search) — scoped
    callers only see their own rows plus deliberately-global ones, so scoped
    answer text can never cross users.
    """
    try:
        from core.vector_store import get_vector_store
        return get_vector_store().search(question, "sql_query", k, scope_key=scope_key)
    except Exception:
        return []

def retrieve_routing_examples(request: str, k: int = 3,
                              scope_key: str | None = None) -> list[dict]:
    """Return up to *k* past (user request, confirmed intent) pairs similar to *request*."""
    try:
        from core.vector_store import get_vector_store
        return get_vector_store().search(request, "routing_example", k, scope_key=scope_key)
    except Exception:
        return []

def retrieve_recent_incidents(query: str = "solar inverter fault alert",
                              k: int = 10,
                              scope_key: str | None = None) -> list[dict]:
    """Return up to *k* incident descriptions semantically close to *query*."""
    try:
        from core.vector_store import get_vector_store
        return get_vector_store().search(query, "om_incident", k, scope_key=scope_key)
    except Exception:
        return []