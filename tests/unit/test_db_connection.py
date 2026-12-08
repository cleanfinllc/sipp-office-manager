"""
Unit tests for db/connection.py — CompatibleConnection SQL conversion,
_SQLiteCompatConnection, pool lifecycle, and get_connection() routing.
No real database required.
"""
import sys
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

from db.connection import CompatibleConnection, _SQLiteCompatConnection


# ── CompatibleConnection._convert_sql ─────────────────────────────────────────

class TestSqlPlaceholderConversion:
    """? and :name placeholders are converted to %s / %(name)s."""

    def test_question_mark_single(self):
        assert CompatibleConnection._convert_sql("SELECT * FROM t WHERE id = ?") \
               == "SELECT * FROM t WHERE id = %s"

    def test_question_mark_multiple(self):
        sql = "INSERT INTO runs (a, b) VALUES (?, ?)"
        assert CompatibleConnection._convert_sql(sql) \
               == "INSERT INTO runs (a, b) VALUES (%s, %s)"

    def test_named_placeholder(self):
        sql = "SELECT * FROM runs WHERE agent_key = :key"
        assert CompatibleConnection._convert_sql(sql) \
               == "SELECT * FROM runs WHERE agent_key = %(key)s"

    def test_named_placeholder_not_double_colon(self):
        sql = "SELECT col::text FROM t"
        result = CompatibleConnection._convert_sql(sql)
        assert "::text" in result   # double-colon cast preserved
        assert "%(text)s" not in result

    def test_literal_string_question_mark_preserved(self):
        # ? inside single-quoted string should NOT be converted
        sql = "SELECT '?' AS q FROM t WHERE id = ?"
        result = CompatibleConnection._convert_sql(sql)
        assert "'?'" in result
        assert result.endswith("%s")

    def test_percent_inside_string_escaped(self):
        # Literal % inside a string must be escaped to %% so psycopg2 won't interpret it
        sql = "SELECT 'LIKE 50%' AS label FROM t WHERE id = ?"
        result = CompatibleConnection._convert_sql(sql)
        assert "'LIKE 50%%'" in result
        assert result.endswith("%s")

    def test_no_placeholders_unchanged(self):
        sql = "SELECT * FROM runs ORDER BY started_at DESC"
        assert CompatibleConnection._convert_sql(sql) == sql

    def test_mixed_named_and_positional_raises_no_error(self):
        # Should not raise; the caller is responsible for consistent usage
        sql = "SELECT * FROM t WHERE a = ? AND b = :b"
        result = CompatibleConnection._convert_sql(sql)
        assert "%s" in result
        assert "%(b)s" in result

    def test_colon_inside_string_literal_preserved(self):
        # ':word' inside a quoted literal is data, not a named parameter.
        # The old trailing-regex pass rewrote 'api:2026-…' → 'api%(2026)s-…',
        # which died at execute time with an opaque psycopg2 TypeError.
        sql = "SELECT * FROM om_scan_log WHERE source_id LIKE 'api:2026-08-0%'"
        result = CompatibleConnection._convert_sql(sql)
        assert "'api:2026-08-0%%'" in result
        assert "%(" not in result

    def test_time_literal_inside_string_preserved(self):
        sql = "SELECT * FROM t WHERE label = 'run at 10:30' AND id = :id"
        result = CompatibleConnection._convert_sql(sql)
        assert "'run at 10:30'" in result
        assert result.endswith("%(id)s")

    def test_placeholder_cast_survives(self):
        # The cache guard in ingest_inverter_day depends on this exact shape.
        sql = "UPDATE t SET a = ? WHERE ?::date >= b::date"
        assert CompatibleConnection._convert_sql(sql) \
               == "UPDATE t SET a = %s WHERE %s::date >= b::date"


# ── CompatibleConnection context manager ─────────────────────────────────────

class TestCompatibleConnectionContextManager:
    def _make_conn(self):
        pg = MagicMock()
        pg.closed = False
        return CompatibleConnection(pg)

    def test_commits_on_clean_exit(self):
        conn = self._make_conn()
        with conn:
            pass
        conn._conn.commit.assert_called_once()
        conn._conn.close.assert_called_once()

    def test_rolls_back_on_exception(self):
        conn = self._make_conn()
        with pytest.raises(ValueError):
            with conn:
                raise ValueError("boom")
        conn._conn.rollback.assert_called_once()
        conn._conn.commit.assert_not_called()

    def test_pool_putconn_on_close(self):
        pg = MagicMock()
        pool = MagicMock()
        conn = CompatibleConnection(pg, pool_ref=pool)
        conn.close()
        pool.putconn.assert_called_once_with(pg)
        pg.close.assert_not_called()

    def test_no_pool_closes_directly(self):
        pg = MagicMock()
        conn = CompatibleConnection(pg, pool_ref=None)
        conn.close()
        pg.close.assert_called_once()


# ── _SQLiteCompatConnection SQL conversion ────────────────────────────────────

class TestSQLiteCompatConversion:
    def test_percent_s_to_question(self):
        sql = "SELECT * FROM t WHERE id = %s"
        assert _SQLiteCompatConnection._convert_sql(sql) \
               == "SELECT * FROM t WHERE id = ?"

    def test_named_percent_to_question(self):
        sql = "SELECT * FROM t WHERE agent_key = %(key)s"
        assert _SQLiteCompatConnection._convert_sql(sql) \
               == "SELECT * FROM t WHERE agent_key = ?"

    def test_type_cast_stripped(self):
        sql = "SELECT col::text FROM t"
        assert "::text" not in _SQLiteCompatConnection._convert_sql(sql)

    def test_true_false_converted(self):
        sql = "SELECT TRUE, FALSE FROM t"
        result = _SQLiteCompatConnection._convert_sql(sql)
        assert "1" in result and "0" in result

    def test_ilike_to_like(self):
        sql = "SELECT * FROM t WHERE name ILIKE %s"
        assert "LIKE" in _SQLiteCompatConnection._convert_sql(sql)

    def test_current_date_replaced(self):
        sql = "SELECT * FROM t WHERE d = CURRENT_DATE"
        assert "date('now')" in _SQLiteCompatConnection._convert_sql(sql)


# ── get_connection() routing ──────────────────────────────────────────────────

class TestGetConnectionRouting:
    def test_no_db_host_raises_without_sqlite_file(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DB_HOST", raising=False)
        # Use a name that is guaranteed not to exist as a .db file on disk
        import db.connection as conn_mod
        monkeypatch.setattr(conn_mod, "_DB_NAME_MAP",
                            {"office_manager": "definitely_nonexistent_xyz123"})
        from db.connection import get_connection
        with pytest.raises(RuntimeError, match="not found"):
            get_connection("office_manager")

    def test_with_db_host_tries_postgres(self, monkeypatch):
        monkeypatch.setenv("DB_HOST", "127.0.0.1")
        monkeypatch.setenv("DB_PORT", "5432")
        monkeypatch.setenv("DB_USER", "sipp_app")
        monkeypatch.setenv("DB_PASSWORD", "test")
        with patch("db.connection.psycopg2") as mock_pg:
            mock_conn = MagicMock()
            mock_pg.connect.return_value = mock_conn
            mock_pg.__bool__ = lambda self: True
            import db.connection as conn_mod
            conn_mod.PSYCOPG2_AVAILABLE = True
            conn_mod._pools = {}
            from db.connection import get_connection
            conn = get_connection("office_manager")
            # Should have attempted a connection (pool or direct)
            assert conn is not None
