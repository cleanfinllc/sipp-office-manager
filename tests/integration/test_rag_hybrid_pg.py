"""Hybrid retrieval against a real Postgres (pgvector + tsvector).

Vector-only retrieval could not find a document whose exact words matched but
whose embedding drifted (vendor names, model numbers), and keyword-only could
not find a paraphrase. This test seeds rows where the two rankings disagree and
pins the fused order, the metadata filter, and the scope rule.

Skips with a NAMED reason when the test stack is absent or when migration
0019 has not been applied — never silently.
"""
from __future__ import annotations

import json
import os

import pytest

psycopg2 = pytest.importorskip("psycopg2")

PORT = int(os.environ.get("SIPP_TEST_DB_PORT", "15434"))
DB = dict(host="127.0.0.1", port=PORT, dbname="office_manager_db",
          user="sipp_app", password="sipp_local", connect_timeout=3)


def _connect():
    try:
        return psycopg2.connect(**DB)
    except Exception as exc:  # noqa: BLE001 - the skip reason carries it
        pytest.skip(f"test Postgres not reachable on 127.0.0.1:{PORT}: {exc}")


def _require_hybrid_schema(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT count(*) FROM information_schema.columns
             WHERE table_name = 'rag_documents'
               AND column_name IN ('source_key', 'content_sha256', 'tsv')
        """)
        if cur.fetchone()[0] != 3:
            pytest.skip(
                "rag_documents is missing source_key/content_sha256/tsv — "
                "apply migrations/office_manager_db/0019_rag_source_key_hybrid "
                "or db/schema/schema_office_manager_db.sql to the test stack")


def _vec(hot: int, weight: float = 1.0) -> str:
    """A 768-dim vector with one hot dimension (the column's fixed width)."""
    v = [0.0] * 768
    v[hot] = weight
    return json.dumps(v)


@pytest.fixture()
def seeded():
    conn = _connect()
    _require_hybrid_schema(conn)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM rag_documents WHERE doc_type = 'om_case_test'")
    rows = [
        # (source_key, content, embedding, metadata, scope_key)
        ("case:both", "inverter offline communications fault on site alpha",
         _vec(0), {"site_id": "1", "incident_id": "11"}, None),
        ("case:vector", "panel soiling reduced yield",
         _vec(0, 0.7), {"site_id": "1", "incident_id": "12"}, None),
        ("case:other-site", "inverter offline at site beta",
         _vec(0, 0.6), {"site_id": "2", "incident_id": "13"}, None),
        ("case:scoped", "inverter offline scoped document",
         _vec(1, 1.0), {"site_id": "1", "incident_id": "14"}, "llc9"),
    ]
    with conn.cursor() as cur:
        for key, content, emb, meta, scope in rows:
            cur.execute(
                "INSERT INTO rag_documents "
                "(doc_type, content, embedding, metadata, scope_key, source_key) "
                "VALUES ('om_case_test', %s, %s::vector, %s, %s, %s)",
                (content, emb, json.dumps(meta), scope, key))
    conn.commit()
    yield conn
    with conn.cursor() as cur:
        cur.execute("DELETE FROM rag_documents WHERE doc_type = 'om_case_test'")
    conn.commit()
    conn.close()


@pytest.fixture()
def store(monkeypatch):
    from core.vector_store import PGVectorStore

    s = PGVectorStore()
    s._available = True
    # Deterministic vector: the query points at dimension 0.
    monkeypatch.setattr(s, "embed", lambda text, task_type="RETRIEVAL_QUERY": [1.0] + [0.0] * 767)
    return s


def test_rank_one_in_both_retrievers_wins(seeded, store):
    results = store.hybrid_search("inverter offline", ["om_case_test"], k=5)
    assert results, "hybrid_search returned nothing"
    assert results[0]["metadata"]["incident_id"] == "11"
    keys = [r["metadata"]["incident_id"] for r in results]
    # The vector-only document is still reachable — that is the point of fusing.
    assert "12" in keys


def test_metadata_filter_excludes_another_site_before_ranking(seeded, store):
    results = store.hybrid_search("inverter offline", ["om_case_test"], k=10,
                                  filters={"site_id": "1"})
    ids = [r["metadata"]["incident_id"] for r in results]
    assert "13" not in ids, "a site-2 row consumed a slot in a site-1 query"
    assert "11" in ids


def test_scope_isolation_holds(seeded, store):
    scoped = store.hybrid_search("inverter offline", ["om_case_test"], k=10,
                                 scope_key="llc1")
    scoped_ids = [r["metadata"]["incident_id"] for r in scoped]
    assert "14" not in scoped_ids, "another LLC's scoped row leaked"

    full = store.hybrid_search("inverter offline", ["om_case_test"], k=10)
    full_ids = [r["metadata"]["incident_id"] for r in full]
    assert "14" in full_ids, "a full-access caller must see every row"


def test_unsupported_filter_key_raises(seeded, store):
    with pytest.raises(ValueError):
        store.hybrid_search("inverter", ["om_case_test"], filters={"drop": "x"})


def test_precedent_filters_combine_in_the_where_clause(store):
    """inverter_model + status=CLOSED are both applied BEFORE ranking."""
    conn = _connect()
    _require_hybrid_schema(conn)
    rows = [
        ("c:1", "inverter offline model x closed", _vec(0),
         {"inverter_model": "SE-100", "status": "CLOSED", "incident_id": "21"}),
        ("c:2", "inverter offline model x still open", _vec(0),
         {"inverter_model": "SE-100", "status": "DISPATCHED", "incident_id": "22"}),
        ("c:3", "inverter offline other model closed", _vec(0),
         {"inverter_model": "OTHER", "status": "CLOSED", "incident_id": "23"}),
    ]
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM rag_documents WHERE doc_type = 'om_case_test'")
            for key, content, emb, meta in rows:
                cur.execute(
                    "INSERT INTO rag_documents (doc_type, content, embedding, "
                    "metadata, source_key) VALUES ('om_case_test', %s, %s::vector, "
                    "%s, %s)", (content, emb, json.dumps(meta), key))
        conn.commit()
        results = store.hybrid_search(
            "inverter offline", ["om_case_test"], k=10,
            filters={"inverter_model": "SE-100", "status": "CLOSED"})
        assert [r["metadata"]["incident_id"] for r in results] == ["21"]
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM rag_documents WHERE doc_type = 'om_case_test'")
        conn.commit()
        conn.close()
