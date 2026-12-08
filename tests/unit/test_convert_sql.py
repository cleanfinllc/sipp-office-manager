"""A2 — guard test for CompatibleConnection._convert_sql placeholder conversion.

The scanner is the compat layer that lets sqlite3-style agent SQL run on
Postgres (db/connection.py). Its two conversions (``?`` → ``%s``,
``:name`` → ``%(name)s``) must NEVER fire inside a quoted region, or a
literal ``?``/``:`` in a string, identifier, or dollar-quoted body gets
mangled into a psycopg2 placeholder. These cases are the ones the previous
single-quote-only scanner mishandled:
  - ``?``/``:`` inside DOUBLE-quoted identifiers (identifier content)
  - ``?``/``:`` inside DOLLAR-quoted bodies ($$...$$, $tag$...$tag$)
  - backslash-escaped quotes (\\') inside single-quoted literals
  - literal ``%`` in a LIKE pattern (escaped to %% so psycopg2 keeps it)
"""
from __future__ import annotations

from db.connection import CompatibleConnection


def _conv(sql: str) -> str:
    return CompatibleConnection._convert_sql(sql)


class TestPlaceholderConversion:
    def test_positional_question_marks(self):
        assert _conv("SELECT * FROM t WHERE a = ? AND b = ?") == (
            "SELECT * FROM t WHERE a = %s AND b = %s")

    def test_named_colons(self):
        assert _conv("SELECT * FROM t WHERE a = :a AND b = :b") == (
            "SELECT * FROM t WHERE a = %(a)s AND b = %(b)s")

    def test_type_cast_colon_colon_untouched(self):
        assert _conv("SELECT created_at::date FROM runs") == "SELECT created_at::date FROM runs"

    def test_question_mark_inside_single_quotes_untouched(self):
        assert _conv("SELECT 'what ? is this'") == "SELECT 'what ? is this'"

    def test_named_colon_inside_single_quotes_untouched(self):
        # the regression: 'api:2026-08' used to become 'api%(2026)s-08'
        assert _conv("SELECT 'api:2026-08'") == "SELECT 'api:2026-08'"

    def test_percent_inside_single_quotes_escaped_for_psycopg2(self):
        assert _conv("WHERE name LIKE 'abc%'") == "WHERE name LIKE 'abc%%'"

    def test_escaped_quote_sql_standard(self):
        assert _conv("SELECT 'it''s a ?'") == "SELECT 'it''s a ?'"

    def test_escaped_quote_backslash(self):
        assert _conv("SELECT 'it\\'s a ?'") == "SELECT 'it\\'s a ?'"

    def test_question_mark_inside_double_quoted_identifier_untouched(self):
        assert _conv('SELECT "col?name" FROM t WHERE x = ?') == (
            'SELECT "col?name" FROM t WHERE x = %s')

    def test_colon_inside_double_quoted_identifier_untouched(self):
        assert _conv('SELECT "a:b" FROM t') == 'SELECT "a:b" FROM t'

    def test_dollar_quoted_body_untouched(self):
        assert _conv("SELECT $$a ? b :c 100%$$") == "SELECT $$a ? b :c 100%%$$"

    def test_tagged_dollar_quote_body_untouched(self):
        assert _conv("SELECT $body$x ? y :z$body$") == "SELECT $body$x ? y :z$body$"

    def test_mixed_case(self):
        sql = (
            "SELECT 'api:2026-08 ?', \"col?name\" "
            "FROM t WHERE a = ? AND b = :b AND c::int > 0"
        )
        expected = (
            "SELECT 'api:2026-08 ?', \"col?name\" "
            "FROM t WHERE a = %s AND b = %(b)s AND c::int > 0"
        )
        assert _conv(sql) == expected
