"""PGVectorStore: Gemini text-embedding-004 + pgvector on office_manager_db."""
from __future__ import annotations

import json
import structlog
from typing import Any

logger = structlog.get_logger(__name__)

# A6: no sys.path shim — the repo root is on sys.path when this module is
# imported (pytest conftest, office_manager.py launcher, and every module
# script's own bootstrap). If this module is ever imported from a bare
# interpreter without the root on sys.path, add packaging metadata
# (pyproject [build-system]/[project]) rather than reintroducing the shim.

_EMBED_MODEL_DEFAULT = "models/gemini-embedding-001"
_DIM_DEFAULT = 768

# Metadata keys `hybrid_search` will filter on. A whitelist, not a sanitizer:
# the key is interpolated into SQL, so anything outside this set raises.
_FILTER_KEYS = frozenset({"site_id", "vendor_id", "incident_id", "status",
                          "inverter_model"})

# Reciprocal Rank Fusion constant (Cormack et al.). 60 is the standard value
# and the one the prompt specifies; it damps rank differences without letting
# one retriever dominate.
_RRF_K = 60


def _content_hash(content: str) -> str:
    """sha256 of the text that produced an embedding (idempotency key part)."""
    import hashlib
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _filters_sql(filters: dict[str, Any] | None) -> tuple[str, list]:
    """``(sql, params)`` over metadata keys, applied in the WHERE clause.

    Applied BEFORE ranking on purpose: a filter applied after the fact lets
    another site's rows consume the top-N slots and silently starve the site
    that asked.
    """
    clauses: list[str] = []
    params: list = []
    for key, value in (filters or {}).items():
        if key not in _FILTER_KEYS:
            raise ValueError(
                f"unsupported rag filter {key!r}; allowed: {sorted(_FILTER_KEYS)}")
        clauses.append(f"d.metadata->>'{key}' = %s")
        params.append(str(value))
    return (" AND " + " AND ".join(clauses)) if clauses else "", params

# S1 — RAG cross-user scoping sentinel.
# scope_key semantics on rag_documents.scope_key:
#   NULL          → deliberately GLOBAL (curated routing examples, incidents) shared by everyone
#   '*'           → FULL-ACCESS caller rows (visible to other full-access callers, never scoped ones)
#   'llc1,llc2'   → scoped caller rows (visible only to the same-scope caller and full-access callers)
_FULL_ACCESS_SCOPE = "*"

def scope_key_for_allowed_llcs(allowed_llcs: set | None) -> str | None:
    """Map a caller's allowed_llcs set to a stored scope_key.

    None (full access) → '*' (never shared with scoped callers);
    a set → ','.join(sorted(...)) so scoping is exact and deterministic.
    An EMPTY set maps to '' (matches no scoped rows → only global rows),
    which is the safe behavior for an authenticated-but-unentitled caller.
    """
    if allowed_llcs is None:
        return _FULL_ACCESS_SCOPE
    return ",".join(sorted(allowed_llcs))


def _get_embed_config():
    """Return (embed_model, embed_dimensions) from llm.json or defaults.

    Resolved through ``config_loader.config_path`` — opening
    ``config/llm.json`` directly reads the TRACKED template, whose values are
    placeholders, and returns them with no error (CLAUDE.md, "Never open a
    config path directly"). Here that silently pinned the embedding model to
    the default while a tenant's ``config/local/llm.json`` said otherwise, and
    embedding spaces are not compatible across models — so retrieval would
    degrade with nothing in the logs to say why.
    """
    try:
        import json
        from core.config_loader import config_path
        cfg_path = config_path("llm.json")
        cfg = json.loads(open(cfg_path, encoding="utf-8").read())
        model = cfg.get("embed_model") or _EMBED_MODEL_DEFAULT
        dims  = int(cfg.get("embed_dimensions") or 0) or _DIM_DEFAULT
        return model, dims
    except Exception:
        return _EMBED_MODEL_DEFAULT, _DIM_DEFAULT

def _get_genai_client():
    """Lazy-init google.genai Client (uses GEMINI_API_KEY from env)."""
    import google.genai as genai
    return genai.Client()

def _scope_sql(scope_key: str | None, alias: str = "") -> tuple[str, list]:
    """The ONE scope predicate, shared by ``search`` and ``hybrid_search``.

    ``scope_key`` None means a full-access caller: no filter at all (entitled
    to every row). Otherwise the caller sees its own scope plus deliberately
    global (NULL) rows — never another scope's.
    """
    if scope_key is None:
        return "", []
    col = f"{alias}.scope_key" if alias else "scope_key"
    return f" AND ({col} = %s OR {col} IS NULL)", [scope_key]


class PGVectorStore:
    """Vector store backed by pgvector on Cloud SQL office_manager_db."""

    def __init__(self):
        self._available: bool | None = None
        self.availability_reason: str = ""

    # ── Availability check ──────────────────────────────────────────────────

    def is_available(self) -> bool:
        """Return True if pgvector extension is installed on office_manager_db.

        ``availability_reason`` says WHY when this is False. The two False
        cases are different problems with different fixes, and collapsing
        them cost a real diagnosis: pgvector was installed all along on
        2026-08-19 while a host whose DB_HOST pointed at the compose-internal
        hostname reported "pgvector not available" — the fix was proxy env,
        not CREATE EXTENSION.
        """
        if self._available is not None:
            return self._available
        try:
            from db.connection import get_connection
            conn = get_connection("office_manager")
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_extension WHERE extname='vector'")
                self._available = cur.fetchone() is not None
            conn.close()
            if not self._available:
                self.availability_reason = (
                    "pgvector extension not installed on office_manager_db "
                    "(CREATE EXTENSION vector)")
        except Exception as exc:
            self._available = False
            self.availability_reason = (
                f"office_manager_db unreachable from this host: "
                f"{type(exc).__name__}: {str(exc)[:120]}")
        return self._available

    # ── Embedding ───────────────────────────────────────────────────────────

    def embed(self, text: str) -> list[float] | None:
        """Generate an embedding vector. Model and dimensions from config/llm.json.

        Uses LiteLLM when embed_model is set to a non-Gemini-native format
        (contains '/' and doesn't start with 'models/'). Falls back to the
        native google.genai client for Gemini models (preserves existing behaviour).

        NOTE: Changing embed_model requires re-indexing all rag_documents rows
        because embedding spaces are incompatible across models.
        """
        embed_model, dim = _get_embed_config()
        try:
            # Use LiteLLM for non-native Gemini model strings (e.g. "openai/text-embedding-3-small")
            if "/" in embed_model and not embed_model.startswith("models/"):
                import litellm
                resp = litellm.embedding(model=embed_model, input=[text])
                return resp.data[0]["embedding"]
            # Native google.genai path (default: "models/gemini-embedding-001")
            from google.genai.types import EmbedContentConfig
            client = _get_genai_client()
            resp = client.models.embed_content(
                model=embed_model,
                contents=[text],
                config=EmbedContentConfig(output_dimensionality=dim),
            )
            return resp.embeddings[0].values
        except Exception as exc:
            logger.warning("embed failed: %s", exc)
            return None

    # ── Upsert ──────────────────────────────────────────────────────────────

    def upsert(self, doc_type: str, content: str,
               metadata: dict[str, Any] | None = None,
               scope_key: str | None = None,
               *, source_key: str | None = None) -> int | None:
        """Embed content and upsert into rag_documents. Returns row id or None.

        ``source_key`` (2026-11-11) names the SOURCE row the document was
        derived from (``incident:<id>``, ``vendor:<name>``) and turns this into
        an idempotent upsert: re-indexing identical content skips the embedding
        call and returns the existing id, and changed content updates the row in
        place (``ON CONFLICT (doc_type, source_key)``, backed by the full unique
        index from migration 0019). Without a key the legacy INSERT behaviour is
        kept for callers that index curated, deliberately-duplicated examples.

        scope_key (S1): caller scope recorded so `search()` can isolate rows.
        None = deliberately global (curated examples); '*' = full-access
        caller rows; a sorted-LLC join = scoped rows. The caller derives it
        via ``scope_key_for_allowed_llcs``.
        """
        if not self.is_available():
            return None
        digest = _content_hash(content) if source_key else None

        if source_key:
            try:
                from db.connection import get_connection
                conn = get_connection("office_manager")
                try:
                    prior = conn.execute(
                        "SELECT id, content_sha256 FROM rag_documents "
                        "WHERE doc_type = %s AND source_key = %s",
                        (doc_type, source_key)).fetchone()
                finally:
                    conn.close()
                if prior is not None and digest and prior["content_sha256"] == digest:
                    logger.debug("upsert %s source_key=%s unchanged", doc_type, source_key)
                    return prior["id"]
            except Exception as exc:
                # A failed lookup must not lose the write: fall through to the
                # ON CONFLICT path, which is the authority on identity.
                logger.warning("upsert pre-check failed: %s", exc)

        vec = self.embed(content)
        if vec is None:
            return None
        try:
            from pgvector.psycopg2 import register_vector
            from db.connection import get_connection
            conn = get_connection("office_manager")
            register_vector(conn._conn)  # register on raw psycopg2 connection
            with conn.cursor() as cur:
                if source_key:
                    cur.execute(
                        """INSERT INTO rag_documents
                               (doc_type, content, embedding, metadata, scope_key,
                                source_key, content_sha256)
                           VALUES (%s, %s, %s::vector, %s, %s, %s, %s)
                           ON CONFLICT (doc_type, source_key) DO UPDATE
                               SET content = EXCLUDED.content,
                                   embedding = EXCLUDED.embedding,
                                   metadata = EXCLUDED.metadata,
                                   scope_key = EXCLUDED.scope_key,
                                   content_sha256 = EXCLUDED.content_sha256,
                                   updated_at = NOW()
                           RETURNING id""",
                        (doc_type, content, json.dumps(vec), json.dumps(metadata or {}),
                         scope_key, source_key, digest),
                    )
                else:
                    cur.execute(
                        """INSERT INTO rag_documents (doc_type, content, embedding, metadata, scope_key)
                           VALUES (%s, %s, %s::vector, %s, %s) RETURNING id""",
                        (doc_type, content, json.dumps(vec), json.dumps(metadata or {}), scope_key),
                    )
                row_id = cur.fetchone()["id"]
            conn.commit()
            conn.close()
            logger.debug("upsert %s id=%s source_key=%s scope_key=%s",
                         doc_type, row_id, source_key, scope_key)
            return row_id
        except Exception as exc:
            logger.warning("upsert failed: %s", exc)
            return None

    # ── Search ──────────────────────────────────────────────────────────────

    def search(self, query: str, doc_type: str, k: int = 3,
               scope_key: str | None = None) -> list[dict]:
        """Return top-k semantically similar documents of given type.

        scope_key (S1): when set (a caller's stored scope), only rows whose
        scope_key equals the caller's OR is NULL (deliberately global) are
        returned. When None (full access) no scope filter is applied — a
        full-access caller is entitled to every row. This is the enforcement
        point that keeps a scoped user's answer text out of another user's
        prompt.
        """
        if not self.is_available():
            return []
        vec = self.embed(query)
        if vec is None:
            return []
        try:
            from pgvector.psycopg2 import register_vector
            from db.connection import get_connection
            conn = get_connection("office_manager")
            register_vector(conn._conn)  # register on raw psycopg2 connection
            with conn.cursor() as cur:
                sql = (
                    "SELECT content, metadata, "
                    "1 - (embedding <=> %s::vector) AS score "
                    "FROM rag_documents "
                    "WHERE doc_type = %s"
                )
                params = [json.dumps(vec), doc_type]
                scope_sql, scope_params = _scope_sql(scope_key)
                sql += scope_sql
                params.extend(scope_params)
                sql += " ORDER BY embedding <=> %s::vector LIMIT %s"
                params.extend([json.dumps(vec), k])
                cur.execute(sql, params)
                rows = cur.fetchall()
            conn.close()
            results = []
            for r in rows:
                results.append({
                    "content": r["content"],
                    "metadata": r["metadata"] if isinstance(r["metadata"], dict) else json.loads(r["metadata"] or "{}"),
                    "score": float(r["score"]),
                })
            return results
        except Exception as exc:
            logger.warning("search failed: %s", exc)
            return []

    # ── Hybrid search ───────────────────────────────────────────────────────

    def hybrid_search(self, query: str, doc_types: str | list[str], *,
                      k: int = 8, filters: dict[str, Any] | None = None,
                      scope_key: str | None = None) -> list[dict]:
        """Vector + keyword retrieval fused with Reciprocal Rank Fusion, in SQL.

        ``doc_types`` is one type or a list. ``filters`` is a dict over the
        metadata keys in :data:`_FILTER_KEYS` (``site_id``, ``vendor_id``,
        ``incident_id``, ``status``) applied in the WHERE clause of BOTH
        retrievers, never post-hoc — a post-hoc filter lets another site's rows
        take the top-N slots and starve the site that asked.

        Scope rules are ``search()``'s, via the shared :func:`_scope_sql`.

        Returns ``[{content, metadata, score, doc_type}]`` ordered by fused
        score. Empty list on any failure or when the store is unavailable —
        callers already treat retrieval as best-effort context.
        """
        if not self.is_available():
            return []
        types = [doc_types] if isinstance(doc_types, str) else list(doc_types)
        if not types:
            return []
        vec = self.embed(query)
        if vec is None:
            return []

        filters_sql, filter_params = _filters_sql(filters)
        scope_sql, scope_params = _scope_sql(scope_key, alias="d")
        pool = max(k * 4, 20)

        sql = f"""
            WITH q AS (SELECT websearch_to_tsquery('english', %s) AS tsq),
            vec AS (
                SELECT d.id,
                       ROW_NUMBER() OVER (ORDER BY d.embedding <=> %s::vector) AS rn
                  FROM rag_documents d
                 WHERE d.doc_type = ANY(%s)
                   AND d.embedding IS NOT NULL
                   {scope_sql}
                   {filters_sql}
                 ORDER BY d.embedding <=> %s::vector
                 LIMIT %s
            ),
            kw AS (
                SELECT d.id,
                       ROW_NUMBER() OVER (ORDER BY ts_rank_cd(d.tsv, q.tsq) DESC) AS rn
                  FROM rag_documents d, q
                 WHERE d.doc_type = ANY(%s)
                   AND d.tsv @@ q.tsq
                   {scope_sql}
                   {filters_sql}
                 ORDER BY ts_rank_cd(d.tsv, q.tsq) DESC
                 LIMIT %s
            )
            SELECT d.id, d.doc_type, d.content, d.metadata,
                   COALESCE(1.0 / ({_RRF_K} + v.rn), 0)
                 + COALESCE(1.0 / ({_RRF_K} + w.rn), 0) AS score
              FROM rag_documents d
              LEFT JOIN vec v ON v.id = d.id
              LEFT JOIN kw  w ON w.id = d.id
             WHERE v.id IS NOT NULL OR w.id IS NOT NULL
             ORDER BY score DESC, d.id
             LIMIT %s
        """
        params = (
            [query, json.dumps(vec), types, *scope_params, *filter_params,
             json.dumps(vec), pool,
             types, *scope_params, *filter_params, pool,
             k]
        )

        try:
            from pgvector.psycopg2 import register_vector
            from db.connection import get_connection
            conn = get_connection("office_manager")
            register_vector(conn._conn)
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("hybrid_search failed: %s", exc)
            return []

        out = []
        for r in rows:
            meta = r["metadata"]
            out.append({
                "content": r["content"],
                "metadata": meta if isinstance(meta, dict) else json.loads(meta or "{}"),
                "score": float(r["score"]),
                "doc_type": r["doc_type"],
            })
        return out


# ── Module-level singleton ──────────────────────────────────────────────────

_store: PGVectorStore | None = None

def get_vector_store() -> PGVectorStore:
    """Return the module-level PGVectorStore singleton."""
    global _store
    if _store is None:
        _store = PGVectorStore()
    return _store