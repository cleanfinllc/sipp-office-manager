"""LLM-generated SQL guard for the DuckDB data analyst.

`DataAnalyst._execute` runs SQL produced by the LLM from user chat text against
an in-memory DuckDB that can otherwise reach the local filesystem
(`read_csv`, `COPY ... TO`, `ATTACH`, `INSTALL`/`LOAD`). `_assert_read_only_sql`
is the last gate: single read-only SELECT only, everything else raises.
"""
from __future__ import annotations

import pytest

from core.data_analyst import _assert_read_only_sql, UnsafeSQLError


@pytest.mark.parametrize("sql", [
    "SELECT * FROM ar.ppa_invoices",
    "  select project_co from om.site_registry where entity_type = 'spv'  ",
    "WITH x AS (SELECT 1 AS n) SELECT n FROM x",
    "SELECT * FROM om.incident_tracker;",  # trailing semicolon tolerated
])
def test_allows_single_read_only_select(sql):
    out = _assert_read_only_sql(sql)
    assert out.upper().startswith(("SELECT", "WITH"))
    assert ";" not in out


@pytest.mark.parametrize("sql", [
    "INSERT INTO ar.ppa_invoices VALUES (1)",
    "UPDATE om.site_registry SET entity_type = 'spv'",
    "DELETE FROM ap.invoices",
    "DROP TABLE om.site_registry",
    "CREATE TABLE evil AS SELECT 1",
    "ALTER TABLE om.site_registry ADD COLUMN x INT",
    "COPY (SELECT 1) TO '/tmp/leak.csv'",
    "ATTACH '/etc/passwd' AS p",
    "INSTALL httpfs",
    "LOAD httpfs",
    "PRAGMA database_list",
    "SET enable_external_access=true",
    "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT * FROM read_parquet('s3://x/y')",
    "SELECT 1; DROP TABLE om.site_registry",  # second statement
    "",
    "   ",
])
def test_rejects_writes_ddl_and_file_access(sql):
    with pytest.raises(UnsafeSQLError):
        _assert_read_only_sql(sql)
