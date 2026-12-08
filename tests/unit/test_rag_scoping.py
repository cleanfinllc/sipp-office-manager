"""S1 — RAG store must not leak scoped data cross-user (kimi-k3 finding S1/B3).

Three invariants are pinned here:
  1. An upsert under scope A is never returned to a search under scope B —
     the search SQL must filter on `scope_key = :caller OR scope_key IS NULL`.
  2. Answer text is never persisted — the RAG upsert stores the reusable
     (question, SQL) pattern only, never the synthesized natural-language
     answer that carries row-level LLC data.
  3. A deliberately-global row (scope_key NULL, e.g. curated routing
     examples) stays shared with every caller.

The SQL-filter semantics are verified against a fake connection so the test
runs headless (no Postgres/pgvector required).
"""
from __future__ import annotations

from core.data_analyst import DataAnalyst
from core.rag_retriever import retrieve_routing_examples, retrieve_similar_queries
from core.vector_store import PGVectorStore, get_vector_store, scope_key_for_allowed_llcs


# ── scope_key derivation ────────────────────────────────────────────────────

class TestScopeKeyDerivation:
    def test_full_access_maps_to_star(self):
        assert scope_key_for_allowed_llcs(None) == "*"

    def test_llc_set_maps_to_sorted_join(self):
        assert scope_key_for_allowed_llcs({"B", "A", "C"}) == "A,B,C"

    def test_empty_set_maps_to_empty_string(self):
        # matches no scoped rows → only global rows are visible. Safe default
        # for an authenticated-but-unentitled caller.
        assert scope_key_for_allowed_llcs(set()) == ""


# ── Search SQL isolation (fake connection) ──────────────────────────────────

class _Recorder:
    def __init__(self):
        self.sql = None
        self.params = None

    def execute(self, sql, params):
        self.sql = sql
        self.params = params
        return self

    def fetchall(self):
        return []


class _Cursor:
    def __init__(self, recorder):
        self._rec = recorder

    def __enter__(self):
        return self._rec

    def __exit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self):
        self.recorder = _Recorder()
        self._conn = object()  # register_vector touches the raw psycopg2 conn

    def cursor(self, cursor_factory=None):
        return _Cursor(self.recorder)

    def close(self):
        pass


def _scoped_search(monkeypatch, scope_key):
    """Run PGVectorStore.search against a fake DB and return the executed SQL/params."""
    store = PGVectorStore()
    monkeypatch.setattr(store, "is_available", lambda: True)
    monkeypatch.setattr(store, "embed", lambda text: [0.1] * 768)
    conn = _FakeConn()
    import db.connection as db_conn_mod
    import pgvector.psycopg2 as pgvec_mod
    monkeypatch.setattr(db_conn_mod, "get_connection", lambda module: conn)
    monkeypatch.setattr(pgvec_mod, "register_vector", lambda raw: None)
    store.search("some question", "sql_query", k=3, scope_key=scope_key)
    return conn.recorder.sql, conn.recorder.params


class TestSearchScopeFilter:
    def test_scoped_search_filters_to_caller_scope_or_global(self, monkeypatch):
        sql, params = _scoped_search(monkeypatch, "A,B")
        assert "scope_key = %s OR scope_key IS NULL" in sql
        assert "A,B" in params

    def test_full_access_search_has_no_scope_filter(self, monkeypatch):
        sql, params = _scoped_search(monkeypatch, None)
        assert "scope_key" not in sql
        # params are just [vec, doc_type, vec, k]
        assert params[-1] == 3


class TestRetrievalThreadsScope:
    def test_retrieve_similar_queries_passes_scope(self, monkeypatch):
        store = get_vector_store()
        monkeypatch.setattr(store, "search",
                            lambda q, t, k, scope_key: [{"content": "x", "metadata": {}, "score": 1.0}])
        examples = retrieve_similar_queries("q", k=2, scope_key="A,B")
        assert examples == [{"content": "x", "metadata": {}, "score": 1.0}]

    def test_retrieve_routing_examples_passes_scope(self, monkeypatch):
        store = get_vector_store()
        monkeypatch.setattr(store, "search",
                            lambda q, t, k, scope_key: [{"content": "y", "metadata": {}, "score": 1.0}])
        assert retrieve_routing_examples("req", k=3, scope_key=None)


# ── answer() never persists the synthesized answer ──────────────────────────

class _FakeVectorStore:
    def __init__(self):
        self.upserts = []

    def upsert(self, doc_type, content, metadata, scope_key=None):
        self.upserts.append((doc_type, content, metadata, scope_key))
        return 1


def _analyst_with_fake_store(monkeypatch, fake_store):
    class _LLM:
        def generate_sql(self, question, schema):
            return "SELECT 1"

        def chat(self, message):
            return "THE SECRET ANSWER CONTAINING LLC ROW DATA"

    analyst = DataAnalyst(_LLM())
    monkeypatch.setattr("core.vector_store.get_vector_store", lambda: fake_store)
    return analyst


class TestAnswerUpsert:
    def test_answer_text_never_persisted(self, monkeypatch):
        fake = _FakeVectorStore()
        analyst = _analyst_with_fake_store(monkeypatch, fake)
        analyst.answer("how much revenue in Q1?", allowed_llcs={"A", "B"})
        assert fake.upserts, "expected a RAG upsert for the successful run"
        doc_type, content, metadata, scope_key = fake.upserts[-1]
        assert doc_type == "sql_query"
        assert "THE SECRET ANSWER" not in content, "answer text leaked into RAG content"
        assert "Answer:" not in content
        assert "Q:" in content and "SQL:" in content
        assert metadata["sql"] == "SELECT 1"
        assert scope_key == "A,B"

    def test_full_access_upsert_uses_star_scope(self, monkeypatch):
        fake = _FakeVectorStore()
        analyst = _analyst_with_fake_store(monkeypatch, fake)
        analyst.answer("how much revenue in Q1?", allowed_llcs=None)
        doc_type, content, metadata, scope_key = fake.upserts[-1]
        assert scope_key == "*"


# ── Poisoned example guard ──────────────────────────────────────────────────

def test_generate_sql_skips_examples_whose_sql_is_not_read_only(monkeypatch):
    """Defense in depth: a stored example whose SQL would fail
    _assert_read_only_sql must never be injected into the SQL prompt."""

    class _LLM:
        def generate_sql(self, question, schema):
            return schema  # capture the final system prompt

    analyst = DataAnalyst(_LLM())
    poisoned = [{"content": "Q: x\nSQL:\nDROP TABLE users",
                 "metadata": {"sql": "DROP TABLE users", "question": "x"},
                 "score": 0.99}]
    monkeypatch.setattr(
        "core.rag_retriever.retrieve_similar_queries",
        lambda q, k, scope_key: poisoned,
    )
    result = analyst._generate_sql("x", allowed_llcs={"A"})
    prompt = result["sql"]
    assert "DROP TABLE" not in prompt

