"""is_available() must say WHY it is False — the two reasons are different bugs.

"office_manager_db unreachable" and "pgvector extension not installed" have
different fixes (env/proxy vs CREATE EXTENSION), and collapsing them cost a
real diagnosis on 2026-08-19: pgvector was installed all along while a host
whose DB_HOST pointed at the compose-internal hostname reported "pgvector not
available" — the operator was told to install an extension that existed.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import core.vector_store as vs  # noqa: E402


def test_connection_failure_reports_unreachable_not_missing(monkeypatch):
    import db.connection as dbc
    monkeypatch.setattr(dbc, "get_connection", lambda name: (_ for _ in ()).throw(
        OSError("could not translate host name \"postgres\" to address")))
    store = vs.PGVectorStore()
    assert store.is_available() is False
    assert "unreachable" in store.availability_reason
    assert "translate host name" in store.availability_reason
    assert "not installed" not in store.availability_reason


def test_missing_extension_reports_the_extension(monkeypatch):
    class Cur:
        def execute(self, *a): pass
        def fetchone(self): return None          # no pg_extension row
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class Conn:
        def cursor(self): return Cur()
        def close(self): pass

    import db.connection as dbc
    monkeypatch.setattr(dbc, "get_connection", lambda name: Conn())
    store = vs.PGVectorStore()
    assert store.is_available() is False
    assert "not installed" in store.availability_reason
    assert "unreachable" not in store.availability_reason


def test_installed_extension_reports_available(monkeypatch):
    class Cur:
        def execute(self, *a): pass
        def fetchone(self): return (1,)
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class Conn:
        def cursor(self): return Cur()
        def close(self): pass

    import db.connection as dbc
    monkeypatch.setattr(dbc, "get_connection", lambda name: Conn())
    store = vs.PGVectorStore()
    assert store.is_available() is True
    assert store.availability_reason == ""
