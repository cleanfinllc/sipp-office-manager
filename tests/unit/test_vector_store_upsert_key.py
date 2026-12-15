"""``PGVectorStore.upsert`` with a ``source_key`` is an upsert, not an append.

Measured before this fix: production held 3,128 ``om_incident`` documents for
335 tickets, because ``upsert`` was a plain INSERT and every re-index appended
another copy. The two properties that matter:

  * same content twice -> ONE row and ONE embedding call (the hash pre-check);
  * changed content    -> ONE row and TWO embedding calls (the ON CONFLICT
    update), with the new text stored.

The no-key behaviour is asserted too, because curated example documents rely on
it and must keep working.
"""
from __future__ import annotations

import sys
import types

import pytest

from core.vector_store import PGVectorStore, _content_hash


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._row = self._conn._run(sql, params)

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._conn.rows.values())


class _FakeConn:
    """Just enough of ``CompatibleConnection`` for ``upsert()``."""

    def __init__(self):
        self._conn = object()          # register_vector() is patched out
        self.rows = {}                 # (doc_type, source_key) -> row
        self.plain_rows = []           # no-key inserts
        self.next_id = 1
        self.commits = 0
        self.closed = False

    def execute(self, sql, params=None):
        cur = _FakeCursor(self)
        cur._row = self._run(sql, params)
        return cur

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True

    def _run(self, sql, params):
        norm = " ".join(sql.split())
        if norm.startswith("SELECT id, content_sha256"):
            doc_type, source_key = params
            row = self.rows.get((doc_type, source_key))
            if row is None:
                return None
            return {"id": row["id"], "content_sha256": row["content_sha256"]}
        if norm.startswith("INSERT INTO rag_documents"):
            if "source_key" in norm:
                doc_type, content = params[0], params[1]
                source_key, digest = params[5], params[6]
                key = (doc_type, source_key)
                existing = self.rows.get(key)
                if existing is not None:
                    existing["content"] = content
                    existing["content_sha256"] = digest
                    return {"id": existing["id"]}
                row = {"id": self.next_id, "content": content,
                       "content_sha256": digest}
                self.rows[key] = row
                self.next_id += 1
                return {"id": row["id"]}
            row = {"id": self.next_id, "content": params[1]}
            self.plain_rows.append(row)
            self.next_id += 1
            return {"id": row["id"]}
        raise AssertionError(f"unexpected SQL: {norm}")


class _CountingStore(PGVectorStore):
    def __init__(self):
        super().__init__()
        self.embed_calls = 0
        self._available = True

    def is_available(self) -> bool:
        return True

    def embed(self, text, task_type: str = "RETRIEVAL_DOCUMENT"):
        self.embed_calls += 1
        return [0.1] * 8


@pytest.fixture()
def fake_db(monkeypatch):
    conn = _FakeConn()
    import db.connection as db_conn
    monkeypatch.setattr(db_conn, "get_connection", lambda module: conn)

    reg = types.ModuleType("pgvector.psycopg2")
    reg.register_vector = lambda *a, **k: None
    pkg = types.ModuleType("pgvector")
    pkg.psycopg2 = reg
    monkeypatch.setitem(sys.modules, "pgvector", pkg)
    monkeypatch.setitem(sys.modules, "pgvector.psycopg2", reg)
    yield conn


def test_same_content_twice_is_one_row_and_one_embed(fake_db):
    store = _CountingStore()

    first = store.upsert("om_incident", "Site A: inverter offline",
                         {"incident_id": 7}, source_key="incident:7")
    second = store.upsert("om_incident", "Site A: inverter offline",
                          {"incident_id": 7}, source_key="incident:7")

    assert first == second
    assert len(fake_db.rows) == 1
    assert store.embed_calls == 1, "unchanged content must not re-embed"
    assert fake_db.rows[("om_incident", "incident:7")]["content_sha256"] == \
        _content_hash("Site A: inverter offline")


def test_changed_content_updates_one_row_and_reembeds(fake_db):
    store = _CountingStore()

    store.upsert("om_incident", "Site A: inverter offline",
                 {"incident_id": 7}, source_key="incident:7")
    store.upsert("om_incident", "Site A: inverter offline, vendor dispatched",
                 {"incident_id": 7}, source_key="incident:7")

    assert len(fake_db.rows) == 1
    assert store.embed_calls == 2
    row = fake_db.rows[("om_incident", "incident:7")]
    assert row["content"] == "Site A: inverter offline, vendor dispatched"
    assert row["content_sha256"] == _content_hash(
        "Site A: inverter offline, vendor dispatched")


def test_without_source_key_keeps_append_behaviour(fake_db):
    """Curated example documents are deliberately repeatable."""
    store = _CountingStore()

    store.upsert("routing_example", "how do I bill a PPA?", {"intent": "billing"})
    store.upsert("routing_example", "how do I bill a PPA?", {"intent": "billing"})

    assert len(fake_db.plain_rows) == 2
    assert store.embed_calls == 2
