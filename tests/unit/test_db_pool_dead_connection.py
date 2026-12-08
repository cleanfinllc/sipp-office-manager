"""A pooled connection the server dropped is replaced at checkout, not handed out.

2026-12-08, production dashboard: the pool's idle connection had been dropped
by Cloud SQL, the next request's first query raised "server closed the
connection unexpectedly", and ``CompatibleConnection.__exit__`` then rolled
back the dead connection, so the log showed "InterfaceError: connection
already closed" in place of the real error. Fakes here mirror the psycopg2
surface the code touches (``closed``, ``autocommit``, ``cursor()`` as a
context manager, pool ``getconn``/``putconn(conn, close=)``).
"""
from __future__ import annotations

import pytest

import db.connection as dbc


class _Cur:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if self._conn.dead:
            self._conn.closed = 2
            raise dbc.psycopg2.OperationalError("server closed the connection unexpectedly")
        self._conn.queries.append((sql, self._conn.autocommit))


class _Conn:
    def __init__(self, dead=False):
        self.dead = dead
        self.closed = 0
        self.autocommit = False
        self.queries = []
        self.rollbacks = 0

    def cursor(self, cursor_factory=None):
        return _Cur(self)

    def rollback(self):
        if self.closed:
            raise dbc.psycopg2.InterfaceError("connection already closed")
        self.rollbacks += 1

    def commit(self):
        if self.closed:
            raise dbc.psycopg2.InterfaceError("connection already closed")


class _Pool:
    def __init__(self, conns):
        self._conns = list(conns)
        self.put = []

    def getconn(self):
        return self._conns.pop(0)

    def putconn(self, conn, close=False):
        self.put.append((conn, close))


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setattr(dbc, "_init_pool", lambda dsn: None)
    holder = {}

    def install(conns):
        p = _Pool(conns)
        monkeypatch.setattr(dbc, "_pools", {dbc._get_postgres_dsn("om"): p})
        holder["p"] = p
        return p

    return install


def test_a_dead_pooled_connection_is_discarded_and_replaced(pool):
    dead, live = _Conn(dead=True), _Conn()
    p = pool([dead, live])

    conn = dbc.get_connection("om")

    assert conn._conn is live
    assert p.put == [(dead, True)], "the dead one goes back with close=True"


def test_the_ping_opens_no_transaction_and_restores_autocommit(pool):
    live = _Conn()
    pool([live])

    dbc.get_connection("om")

    assert live.queries == [("SELECT 1", True)]
    assert live.autocommit is False


def test_gives_up_with_an_operational_error_when_nothing_answers(pool):
    pool([_Conn(dead=True) for _ in range(dbc._pool_max + 1)])
    with pytest.raises(dbc.psycopg2.OperationalError, match="no live database connection"):
        dbc.get_connection("om")


def test_exit_does_not_mask_the_real_error_with_a_rollback_on_a_dead_connection():
    raw = _Conn(dead=True)
    conn = dbc.CompatibleConnection(raw, pool_ref=_Pool([]))
    with pytest.raises(dbc.psycopg2.OperationalError, match="server closed"):
        with conn:
            conn.execute("SELECT 1")


def test_exit_still_rolls_back_a_live_connection_on_error():
    raw = _Conn()
    conn = dbc.CompatibleConnection(raw, pool_ref=_Pool([]))
    with pytest.raises(ValueError):
        with conn:
            raise ValueError("boom")
    assert raw.rollbacks == 1
