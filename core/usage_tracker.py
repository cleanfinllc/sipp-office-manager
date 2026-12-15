"""Sole writer for ``dashboard_usage`` — what humans actually do in the dashboard.

The autonomous corpus tests what somebody thought to write a scenario for.
This records what people actually use, so the orchestrator can order its
corpus by real traffic and name the endpoints humans hit that no scenario
covers. See ``core/rag_learning.py`` for how these rows become retrievable
knowledge, and ``tests/autonomous/orchestrator/learning.py`` for how the loop
consumes them.

Three rules, all load-bearing:

**Never break a request.** Every entry point is wrapped and swallows its own
errors. A telemetry table that can 500 the dashboard is a worse problem than
the one it solves, and this hook runs on *every* response.

**Never store an identity.** ``actor_hash`` is a salted SHA-256 of the IAP
email. Stable enough to count distinct users and to sequence one person's
journey; not reversible to a person without the salt. The salt comes from
``DASHBOARD_USAGE_SALT`` / ``DASHBOARD_SECRET_KEY``; with neither, hashing is
still applied with a process-local random salt, which degrades journey
sequencing across restarts rather than leaking an address.

**Never store content.** Path only, and normalised — numeric and UUID-ish
segments collapse to ``<id>`` so a run id, invoice id or entity id cannot
land here. No query strings (``?project_co=<LLC>`` is tenant data), no bodies,
no responses. This repository is sanitised for open-source release and these
rows describe named people using a production system.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets

import structlog

logger = structlog.get_logger(__name__)

# Paths that say nothing about how the product is used. Recording them buries
# the signal under polling noise — /health alone is every container probe.
_IGNORED_PREFIXES = (
    "/static/", "/favicon", "/health", "/metrics", "/login", "/logout",
)

# Segment shapes that are identifiers rather than route structure.
_NUMERIC = re.compile(r"^\d+$")
_HEXISH = re.compile(r"^[0-9a-fA-F-]{16,}$")

# Path prefix → dashboard tab. The tab is what a scenario is written against
# (`tab:` in scenarios/*.yaml), so recording it here is what lets the loop
# join human traffic to corpus coverage. Longest prefix wins.
_TAB_PREFIXES: tuple[tuple[str, str], ...] = (
    ("/api/ap/", "ap"),
    ("/api/om/", "om-console"),
    ("/api/omf/", "om-field"),
    ("/api/finance/", "finance"),
    ("/api/terms/", "finance"),
    ("/api/storage/", "storage"),
    ("/api/admin/", "admin"),
    ("/api/users", "admin"),
    ("/api/system/", "admin"),
    ("/api/runs", "admin"),
    ("/api/chat", "chat"),
    ("/api/analyze", "chat"),
    ("/api/ae", "chat"),
    ("/api/agents", "overview"),
    ("/api/kpis", "overview"),
    ("/api/execute/", "overview"),
    ("/run/", "admin"),
)

_SALT_CACHE: str | None = None


def _salt() -> str:
    """Salt for actor hashing. Configured salt, else a process-local random one.

    Falling back to a random salt is deliberate: it degrades cross-restart
    journey sequencing, which is a analysis inconvenience, rather than
    emitting an unsalted hash of an email address, which is reversible by
    dictionary attack against a known user list.
    """
    global _SALT_CACHE
    if _SALT_CACHE is None:
        _SALT_CACHE = (
            os.environ.get("DASHBOARD_USAGE_SALT")
            or os.environ.get("DASHBOARD_SECRET_KEY")
            or secrets.token_hex(16)
        )
    return _SALT_CACHE


def actor_hash(identity: str | None) -> str:
    """Salted, truncated SHA-256 of a user identity. Never the identity itself."""
    if not identity:
        return ""
    digest = hashlib.sha256(f"{_salt()}:{identity}".encode("utf-8")).hexdigest()
    return digest[:32]


def normalise_path(path: str) -> str:
    """Collapse identifier segments so a path is route structure, not data.

    ``/run/943`` → ``/run/<id>``; ``/api/ap/invoice/8f3c…`` → ``…/<id>``. The
    query string is dropped entirely — ``?project_co=<LLC>`` is tenant data,
    and the route is what a scenario asserts on.
    """
    path = (path or "/").split("?", 1)[0]
    parts = []
    for seg in path.split("/"):
        if _NUMERIC.match(seg) or _HEXISH.match(seg):
            parts.append("<id>")
        else:
            parts.append(seg)
    return "/".join(parts) or "/"


def tab_for_path(path: str) -> str:
    """The dashboard tab a path belongs to, or "" when it maps to none.

    Longest prefix wins, so ``/api/runs`` does not shadow a hypothetical
    ``/api/runs/detail`` mapping added later.
    """
    best_prefix, best_tab = "", ""
    for prefix, tab in _TAB_PREFIXES:
        if path.startswith(prefix) and len(prefix) > len(best_prefix):
            best_prefix, best_tab = prefix, tab
    return best_tab


def should_record(path: str, method: str = "GET") -> bool:
    """False for noise: static assets, health probes, auth round-trips."""
    if not path:
        return False
    return not any(path.startswith(p) for p in _IGNORED_PREFIXES)


def record(method: str, path: str, status: int, duration_ms: int | None,
           identity: str | None = None) -> bool:
    """Append one usage event. Returns True if a row landed.

    Swallows every error — this runs inside ``after_request`` on every
    response, and telemetry must never be able to fail a user's request.
    """
    try:
        raw_path = (path or "/").split("?", 1)[0]
        if not should_record(raw_path, method):
            return False
        norm = normalise_path(raw_path)
        from db.connection import get_connection
        conn = get_connection("office_manager")
        try:
            conn.execute(
                "INSERT INTO dashboard_usage "
                "(actor_hash, method, path, tab, status, duration_ms, is_error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (actor_hash(identity), (method or "GET").upper(), norm,
                 tab_for_path(raw_path) or None, int(status),
                 int(duration_ms) if duration_ms is not None else None,
                 bool(status >= 400)),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:
        # Debug, not warning: an un-migrated database would otherwise log once
        # per request forever, which is its own outage.
        logger.debug("usage_tracker.record skipped", error=str(exc))
        return False


# ── Aggregation (read side) ──────────────────────────────────────────────────

def top_paths(days: int = 30, limit: int = 50) -> list[dict]:
    """Most-used endpoints in the window, with their observed error rate."""
    return _query(
        "SELECT path, tab, COUNT(*) AS hits, "
        "       COUNT(DISTINCT actor_hash) AS users, "
        "       SUM(CASE WHEN is_error THEN 1 ELSE 0 END) AS errors, "
        "       ROUND(AVG(duration_ms)) AS avg_ms "
        "  FROM dashboard_usage "
        " WHERE occurred_at >= NOW() - (? || ' days')::interval "
        " GROUP BY path, tab ORDER BY hits DESC LIMIT ?",
        (str(days), limit),
    )


def tab_traffic(days: int = 30) -> list[dict]:
    """Hits per dashboard tab — the ordering signal for the scenario corpus."""
    return _query(
        "SELECT tab, COUNT(*) AS hits, COUNT(DISTINCT actor_hash) AS users "
        "  FROM dashboard_usage "
        " WHERE occurred_at >= NOW() - (? || ' days')::interval "
        "   AND tab IS NOT NULL "
        " GROUP BY tab ORDER BY hits DESC",
        (str(days),),
    )


def error_paths(days: int = 30, limit: int = 25) -> list[dict]:
    """Endpoints humans actually hit errors on.

    This is the highest-value input to the loop: a 500 a real person met is a
    defect with a witness, which is a stronger signal than a scenario that
    nobody would have run.
    """
    return _query(
        "SELECT path, tab, status, COUNT(*) AS hits, "
        "       COUNT(DISTINCT actor_hash) AS users, MAX(occurred_at) AS last_seen "
        "  FROM dashboard_usage "
        " WHERE occurred_at >= NOW() - (? || ' days')::interval "
        "   AND is_error "
        " GROUP BY path, tab, status ORDER BY hits DESC LIMIT ?",
        (str(days), limit),
    )


def _query(sql: str, params: tuple) -> list[dict]:
    """Run a read query, returning [] on any failure.

    Same degradation contract as core/rag_retriever.py: the learning layer is
    an enhancement, and an unavailable one must never take the caller down.
    """
    try:
        from db.connection import get_connection
        conn = get_connection("office_manager")
        try:
            cur = conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("usage_tracker query skipped", error=str(exc))
        return []
