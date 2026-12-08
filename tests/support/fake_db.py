"""A tiny SQL-routing fake connection for read-path unit tests.

Each route is ``(needle, rows_or_callable)``: the first route whose needle is
a substring of the executed SQL answers it. A callable receives the params
tuple and returns the rows. Rows are plain dicts, which support both
``row["col"]`` and ``dict(row)`` — the two ways platform code reads a row.

An unrouted statement raises, so a test cannot pass by a query silently
returning nothing.
"""
from __future__ import annotations


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows or [])

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.executed: list[tuple[str, tuple]] = []
        self.commits = 0
        self.rollbacks = 0

    def route(self, needle, rows):
        self.routes.append((needle, rows))
        return self

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params or ())))
        for needle, rows in self.routes:
            if needle in sql:
                return _Cursor(rows(tuple(params or ())) if callable(rows) else rows)
        raise AssertionError(f"FakeConn: no route for SQL: {sql}")

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1
