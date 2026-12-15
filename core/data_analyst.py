"""
Office Manager — Data Analyst
=============================
Text-to-SQL engine. Data is fetched from Cloud SQL (or SQLite fallback) via
get_connection() and loaded into an in-memory DuckDB instance as named schemas,
so the LLM can write cross-module JOINs in a single query.

Schema access:
  ar.ppa_invoices   ar.bank_deposits   ar.ar_matches
  ap.invoices
  om.site_registry  om.invoice_history om.incident_tracker
  om.cf_daily_summary  om.vendor_contacts
  office_manager.runs  office_manager.routing_log

Flow: question → LLM generates SQL → DuckDB executes → LLM synthesizes answer
"""

from __future__ import annotations

import os
import structlog
import threading

import duckdb
import pandas as pd

logger = structlog.get_logger(__name__)

# A6: no sys.path shim — the repo root is on sys.path when this module is
# imported (pytest conftest, office_manager.py launcher, and every module
# script's own bootstrap). If this module is ever imported from a bare
# interpreter without the root on sys.path, add packaging metadata
# (pyproject [build-system]/[project]) rather than reintroducing the shim.

from db.connection import get_connection  # noqa: E402
from core.portfolio import identifying_terms, is_complement_scope, text_matcher  # noqa: E402
from core.prompts import RenderedPrompt, render  # noqa: E402

import re as _re


class UnsafeSQLError(ValueError):
    """Raised when LLM-generated SQL is not a single read-only SELECT."""


# Write/DDL/privilege/file-access keywords that must never appear in analyst SQL.
# DuckDB additionally exposes local-filesystem reach (read_csv, COPY ... TO,
# ATTACH, INSTALL/LOAD extensions), so those are rejected alongside the usual
# DML/DDL — the analyst runs LLM-authored SQL reachable from user chat text.
_FORBIDDEN_SQL = _re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|DROP|ALTER|TRUNCATE|GRANT|REVOKE|"
    r"COPY|ATTACH|DETACH|INSTALL|LOAD|EXPORT|IMPORT|PRAGMA|CALL|EXECUTE|EXEC|"
    r"SET|RESET|VACUUM|CHECKPOINT|read_csv|read_csv_auto|read_parquet|"
    r"read_json|read_json_auto|read_text|read_blob|glob)\b",
    _re.IGNORECASE,
)


def _assert_read_only_sql(sql: str) -> str:
    """Return the SQL if it is a single read-only SELECT, else raise.

    A crafted question can drive the LLM to emit DDL/DML or DuckDB file-access
    SQL; this is the last gate before execution. Mirrors the reject-list in
    ``mcp_servers/sipp_db_server.py``. Allows a leading CTE (``WITH ... SELECT``).
    """
    normalised = (sql or "").strip().rstrip(";").strip()
    if not normalised:
        raise UnsafeSQLError("Empty SQL.")
    head = normalised.upper()
    if not (head.startswith("SELECT") or head.startswith("WITH")):
        raise UnsafeSQLError("Only SELECT queries are allowed.")
    if ";" in normalised:
        raise UnsafeSQLError("Only a single statement is allowed.")
    if _FORBIDDEN_SQL.search(normalised):
        raise UnsafeSQLError("Query contains a forbidden keyword or file-access function.")
    return normalised


# Tables to load per module (skips missing tables gracefully).
_MODULE_TABLES: dict[str, list[str]] = {
    "ar": ["ppa_invoices", "bank_deposits", "ar_matches", "deposit_invoice_links"],
    "ap": ["invoices", "po_register", "po_match", "payment_runs"],
    "om": [
        "site_registry", "inverter_registry", "invoice_history",
        "incident_tracker", "cf_daily_summary", "vendor_contacts", "dispatch_log",
        # v2 — storage + O&M field extensions
        "storage_registry", "bess_daily_summary",
        "monitoring_sources", "physical_sites", "monitoring_devices",
        "feed_discrepancy_daily",
        "performance_baseline", "performance_kpi_daily",
        "alert_correlation_log", "sla_targets", "technicians",
        "parts_inventory", "equipment_warranty", "pm_templates", "pm_work_orders",
        "pm_schedule",
        "ppa_rate_schedule", "billing_adjustments",
        "tariff_schedule", "dispatch_recommendation", "market_price_daily",
        "storage_warranty_status",
        # Phase 7 — portfolio dimension
        "portfolios",
    ],
    "office_manager": [
        "runs", "routing_log",
        # v2 — contracts + budget
        "contracts", "report_packs", "budget", "cost_allocation_rules",
        # v2 warehouse facts (materialized by WarehouseBuilder)
        "fact_dscr", "fact_tax_equity", "fact_storage", "fact_budget_variance",
    ],
    "finance": [
        "debt_instruments", "debt_schedule",
        "tax_equity_partnerships", "te_allocations", "te_capital_accounts",
        "sale_leasebacks", "slb_schedule",
        "covenants", "dscr_results",
        "reserve_accounts", "reserve_balances",
        "rec_ledger", "depreciation_schedule", "environmental_assets",
    ],
}

# ── Schema description injected into SQL-generation prompt ────────────────
# Both are tracked prompt files (config/prompts/sql_schema_context.md and
# sql_system.md). SCHEMA_CONTEXT is rendered into SQL_SYSTEM_PROMPT; the RAG
# examples _generate_sql adds are sql_system's `examples` variable, so the
# prompt actually sent stays a RenderedPrompt with its id and hash.

SCHEMA_CONTEXT = render("sql_schema_context")


_TABLE_REF = _re.compile(
    r'"?\b(' + "|".join(_MODULE_TABLES) + r')\b"?\s*\.\s*"?([a-z_][a-z0-9_]*)"?',
    _re.IGNORECASE)


def referenced_tables(sql: str) -> set[tuple[str, str]] | None:
    """The ``(module, table)`` pairs a query names, or None to load everything.

    Every question used to copy ~60 tables out of Postgres into DuckDB (5-8 s
    measured 2026-12-02) whatever it asked. The schema prompt requires
    schema-qualified names, so the referenced set is exact; a query naming no
    known table (unqualified names) falls back to the full load.
    """
    found = {(m.lower(), t.lower()) for m, t in _TABLE_REF.findall(sql or "")
             if t.lower() in _MODULE_TABLES.get(m.lower(), ())}
    return found or None


def sql_system_prompt(examples: str = "") -> RenderedPrompt:
    """The text-to-SQL system instruction, with RAG worked examples if any."""
    return render("sql_system", schema_context=SCHEMA_CONTEXT, examples=examples)


SQL_SYSTEM_PROMPT = sql_system_prompt()


#: Tables a SCOPED session may read whole: market or reference data that
#: belongs to no portfolio. Everything else needs an owner key.
_SHARED_TABLES = frozenset({("om", "market_price_daily")})


def _filter_scoped_rows(rows: list[dict], scope: dict,
                        table: tuple[str, str] | None = None) -> list[dict]:
    """Hard-filter loaded rows to a user's entitled scope (pure, unit-tested).

    *scope* keys: llcs, names (llc legal+short names), site_ids, storage_ids,
    ae_site_names, incident_ids. Key precedence below. Rows with a NULL key
    value are dropped when scoping is active.

    DEFAULT-DENY: a table carrying none of the keys is EMPTY for a scoped
    session unless it is listed in _SHARED_TABLES. Until 2026-12-14 such a
    table passed through whole, so a user entitled to one portfolio could
    query every run's output, every debt and lease schedule, reserve balances
    and the vendor directory through the chat.
    """
    if not rows:
        return rows
    if table in _SHARED_TABLES:
        return rows
    cols = rows[0].keys()
    if table == ("ap", "po_match"):
        # Its invoice_id is an AP invoice id; the invoice_ids scope below holds
        # AR ids. Not derivable here, so closed until it carries an owner.
        return []
    if "project_co" in cols:
        return [r for r in rows if r.get("project_co") in scope["llcs"]]
    if "billed_to_llc" in cols:           # ap.invoices
        return [r for r in rows if r.get("billed_to_llc") in scope["names"]]
    if "invoice_id" in cols:              # ar.ar_matches / deposit_invoice_links
        return [r for r in rows if r.get("invoice_id") in scope["invoice_ids"]]
    if "site_id" in cols:
        return [r for r in rows if r.get("site_id") in scope["site_ids"]]
    if "storage_id" in cols:
        return [r for r in rows if r.get("storage_id") in scope["storage_ids"]]
    if "ae_site_name" in cols:            # om.cf_daily_summary
        return [r for r in rows if r.get("ae_site_name") in scope["ae_site_names"]]
    if "entity" in cols:                  # ar.bank_deposits (entity short name)
        return [r for r in rows if r.get("entity") in scope["names"]]
    if "incident_id" in cols:             # om.dispatch_log
        return [r for r in rows if r.get("incident_id") in scope["incident_ids"]]
    return []


#: (column, scope key) pairs that say whose a row is, in the order
#: _filter_scoped_rows reads them.
_OWNER_COLUMNS = (("project_co", "llcs"), ("billed_to_llc", "names"),
                  ("invoice_id", "invoice_ids"), ("site_id", "site_ids"),
                  ("storage_id", "storage_ids"), ("ae_site_name", "ae_site_names"),
                  ("entity", "names"), ("incident_id", "incident_ids"))


def _drop_excluded_rows(rows: list[dict], excluded: dict, matcher,
                        table: tuple[str, str] | None = None) -> list[dict]:
    """The rows a caller with EVERYTHING EXCEPT the excluded entities may read.

    *excluded* has the same keys as a scope, loaded for the left-out entities.
    A row is dropped when ANY owner column says it is theirs. A table with no
    owner column (run logs, the scan log) is the deployment's own: its rows
    stay unless their text names an excluded entity (*matcher*,
    core.portfolio.identifying_terms). A NULL owner is the home portfolio's
    and stays.
    """
    if not rows:
        return rows
    cols = rows[0].keys()
    keys = [(c, k) for c, k in _OWNER_COLUMNS if c in cols]
    if table == ("ap", "po_match"):
        # its invoice_id is an AP id; `invoice_ids` holds AR ids
        keys = [(c, k) for c, k in keys if c != "invoice_id"]
    if keys:
        return [r for r in rows
                if not any(r.get(c) in excluded[k] for c, k in keys)]
    if matcher is None:
        return rows
    return [r for r in rows
            if not any(isinstance(v, str) and matcher.search(v) for v in r.values())]


class DataAnalyst:
    """Text-to-SQL engine backed by DuckDB (in-memory, fed from Cloud SQL / SQLite)."""

    def __init__(self, llm_client):
        self.llm = llm_client

    # ── DuckDB connection ──────────────────────────────────────────────────────

    def _get_conn(self, allowed_llcs: set | None = None,
                  tables: set[tuple[str, str]] | None = None) -> duckdb.DuckDBPyConnection:
        """Return an in-memory DuckDB connection with all module tables loaded.

        Data is fetched from Cloud SQL (via get_connection), then registered as
        DuckDB in-memory tables so cross-module JOINs work in a single SQL
        statement.

        Phase 8 hard scoping: when *allowed_llcs* is given, rows are filtered AT
        LOAD TIME (project_co → site_id → storage_id key precedence), so no
        generated SQL can ever read non-entitled business rows.
        """
        conn = duckdb.connect()

        # S6 — resource limits: the analyst runs LLM-authored SQL reachable
        # from user chat text. A crafted or accidental query must not be able
        # to exhaust container memory or pin every CPU. Conservative defaults,
        # overridable via env for capacity tuning. Same defaults as the
        # documented Cloud Run settings; local override is per-process.
        try:
            conn.execute(
                f"SET memory_limit='{os.environ.get('SIPP_DUCKDB_MEMORY_LIMIT', '4GB')}'"
            )
        except Exception as exc:
            logger.warning("DuckDB memory_limit not applied: %s", exc)
        try:
            conn.execute(f"SET threads={int(os.environ.get('SIPP_DUCKDB_THREADS', '2'))}")
        except Exception as exc:
            logger.warning("DuckDB threads not applied: %s", exc)

        scope: dict = {}
        # "Everything except a restricted portfolio" (the caller holds the home
        # portfolio) filters by what is EXCLUDED: the keys loaded below are
        # then the left-out entities', and a row is dropped when it is theirs.
        complement = is_complement_scope(allowed_llcs)
        key_llcs = (set(allowed_llcs.excluded) if complement
                    else set(allowed_llcs) if allowed_llcs is not None else None)
        withheld = text_matcher(identifying_terms(key_llcs)) if complement else None
        if key_llcs is not None:
            scope = {"llcs": set(key_llcs), "names": set(key_llcs),
                     "site_ids": set(), "storage_ids": set(),
                     "ae_site_names": set(key_llcs), "incident_ids": set(),
                     "invoice_ids": set()}
            try:
                src = get_connection("om")
                try:
                    rows = src.execute(
                        "SELECT site_id FROM site_registry WHERE project_co = ANY(%s)",
                        (list(key_llcs),)).fetchall()
                    scope["site_ids"] = {r["site_id"] for r in rows}
                    rows = src.execute(
                        "SELECT storage_id FROM storage_registry WHERE project_co = ANY(%s)",
                        (list(key_llcs),)).fetchall()
                    scope["storage_ids"] = {r["storage_id"] for r in rows}
                    rows = src.execute(
                        "SELECT DISTINCT ae_site_name FROM inverter_registry "
                        "WHERE site_id = ANY(%s)",
                        (list(scope["site_ids"]) or [-1],)).fetchall()
                    scope["ae_site_names"] |= {r["ae_site_name"] for r in rows}
                    rows = src.execute(
                        "SELECT incident_id FROM incident_tracker "
                        "WHERE site_id = ANY(%s)",
                        (list(scope["site_ids"]) or [-1],)).fetchall()
                    scope["incident_ids"] = {r["incident_id"] for r in rows}
                finally:
                    src.close()
                src = get_connection("ar")
                try:
                    rows = src.execute(
                        "SELECT id FROM ppa_invoices WHERE project_co = ANY(%s)",
                        (list(key_llcs),)).fetchall()
                    scope["invoice_ids"] = {r["id"] for r in rows}
                finally:
                    src.close()
            except Exception as e:
                logger.warning("scope key preload failed: %s", e)
            # llc short names / aliases from config (bank_deposits.entity,
            # ap.invoices.billed_to_llc use short or legal names)
            try:
                import json as _json
                from core.config_loader import config_path as _config_path
                # Local-first — config/entities.json is a CHANGE_ME template.
                ents = _json.load(open(_config_path("entities.json"))).get("entities", [])
                for e in ents:
                    if e.get("legal_name") in key_llcs:
                        if e.get("short_name"):
                            scope["names"].add(e["short_name"])
                        for alias in e.get("invoice_name_aliases") or []:
                            scope["names"].add(alias)
            except Exception as e:
                logger.warning("scope alias preload failed: %s", e)

        for module, module_tables in _MODULE_TABLES.items():
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{module}"')
            wanted = [t for t in module_tables
                      if tables is None or (module, t) in tables]
            if not wanted:
                continue
            src = None
            try:
                src = get_connection(module)
                for table in wanted:
                    try:
                        cur = src.execute(f"SELECT * FROM {table}")
                        raw = cur.fetchall()
                        rows = [dict(r) for r in raw]
                        if complement:
                            rows = _drop_excluded_rows(rows, scope, withheld,
                                                       (module, table))
                        elif allowed_llcs is not None:
                            rows = _filter_scoped_rows(rows, scope, (module, table))
                        if rows:
                            # DuckDB 0.10+ requires explicit registration —
                            # local-variable replacement scan is no longer automatic.
                            df = pd.DataFrame(rows)
                            conn.register("_load_buf", df)
                            conn.execute(
                                f'CREATE TABLE "{module}"."{table}" AS SELECT * FROM _load_buf'
                            )
                        else:
                            col_names = (
                                [d[0] for d in cur.description]
                                if cur.description else []
                            )
                            if col_names:
                                ddl = ", ".join(f'"{c}" VARCHAR' for c in col_names)
                                conn.execute(
                                    f'CREATE TABLE "{module}"."{table}" ({ddl})'
                                )
                        logger.debug("Loaded %s.%s: %d rows", module, table, len(rows))
                    except Exception as e:
                        logger.warning("skip %s.%s: %s", module, table, e)
            except Exception as e:
                logger.warning("Could not load module %s: %s", module, e)
            finally:
                if src is not None:
                    try:
                        src.close()
                    except Exception:
                        pass

        return conn

    # ── Pipeline steps ─────────────────────────────────────────────────────────

    def _generate_sql(self, question: str,
                      allowed_llcs: set | None = None) -> dict:
        examples_block = ""

        # RAG: inject similar past queries as worked examples.
        # S1: the caller's scope is threaded into the retrieval so a scoped
        # user never receives another user's (scoped) rows; a poisoned example
        # whose SQL would fail the read-only guard is skipped outright.
        try:
            from core.vector_store import scope_key_for_allowed_llcs
            from core.rag_retriever import retrieve_similar_queries
            examples = retrieve_similar_queries(
                question, k=2, scope_key=scope_key_for_allowed_llcs(allowed_llcs))
            if examples:
                ex_lines = []
                for i, ex in enumerate(examples, 1):
                    sql_in_ex = (ex.get("metadata") or {}).get("sql", "")
                    try:
                        _assert_read_only_sql(sql_in_ex)
                    except Exception:
                        logger.debug("RAG: skipping example %d — stored SQL not read-only", i)
                        continue
                    ex_lines.append(f"Example {i}:")
                    for line in ex["content"].split("\n"):
                        ex_lines.append(f"  {line}")
                    ex_lines.append("")
                if ex_lines:
                    examples_block = "\n".join(ex_lines)
                logger.debug("RAG: injected %d similar query examples", len(ex_lines) // 3)
        except Exception:
            pass  # graceful degradation

        system_prompt = sql_system_prompt(examples_block)
        sql = self.llm.generate_sql(question, system_prompt)
        return {"sql": sql, "reasoning": ""}

    def _execute(self, sql: str,
                 allowed_llcs: set | None = None) -> tuple[list[str], list[tuple]]:
        safe_sql = _assert_read_only_sql(sql)
        conn = self._get_conn(allowed_llcs, tables=referenced_tables(safe_sql))
        watchdog: threading.Timer | None = None
        try:
            # S6 — query watchdog: a pathological statement (e.g. a cross join
            # the LLM over-produces) must be interrupted rather than hanging the
            # request thread forever. conn.interrupt() is safe from another
            # thread and raises InterruptedError inside the executing thread.
            timeout_s = float(os.environ.get("SIPP_DUCKDB_QUERY_TIMEOUT", "30"))
            watchdog = threading.Timer(timeout_s, conn.interrupt)
            watchdog.daemon = True
            watchdog.start()

            # Defense in depth: revoke DuckDB's local-filesystem reach for the
            # query phase. Data is already materialized in-memory by _get_conn,
            # so nothing legitimate needs external access here.
            try:
                conn.execute("SET enable_external_access=false")
            except Exception:
                pass
            rel = conn.execute(safe_sql)
            cols = [d[0] for d in rel.description] if rel.description else []
            rows = rel.fetchall()
            return cols, rows
        finally:
            if watchdog is not None:
                watchdog.cancel()
            conn.close()

    def _synthesize(self, question: str, cols: list[str],
                    rows: list[tuple], sql: str) -> str:
        if not rows:
            data_str = "(no rows returned)"
        else:
            header = " | ".join(cols)
            body = "\n".join(
                " | ".join("" if v is None else str(v) for v in row)
                for row in rows[:100]
            )
            data_str = f"{header}\n{body}"
            if len(rows) > 100:
                data_str += f"\n... ({len(rows)} total rows, first 100 shown)"

        message = render("analyst_synthesize_question", question=question,
                         sql=sql, data=data_str)
        try:
            return self.llm.chat(message)
        except Exception as e:
            logger.error(f"Synthesize call failed: {e}")
            return f"(synthesis error: {e})\n\nRaw data:\n{data_str}"

    # ── Public API ─────────────────────────────────────────────────────────────

    # ── Portfolio-aware API ────────────────────────────────────────────────────

    def answer_for_portfolio(self, question: str, portfolio_id: int | None = None,
                             portfolio_name: str | None = None) -> dict:
        """Answer a question scoped to a specific portfolio.

        Injects portfolio context into the SQL prompt so the LLM adds
        ``WHERE sr.portfolio_id = N`` or ``AND p.portfolio_name = '...'``
        automatically.
        """
        if portfolio_id or portfolio_name:
            scope = (
                f"IMPORTANT — scope this query to portfolio_id={portfolio_id}"
                if portfolio_id
                else f"IMPORTANT — scope this query to portfolio '{portfolio_name}'"
            )
            scope += (
                ". Always JOIN om.site_registry sr and add "
                "AND sr.portfolio_id = :pid to filter. "
                "If the user says 'all portfolios', omit the filter."
            )
            question = f"{scope}\n\nUser question: {question}"
        return self.answer(question)

    def answer(self, question: str, allowed_llcs: set | None = None) -> dict:
        """
        Full pipeline: question → SQL → execute → synthesize.

        allowed_llcs (Phase 8): when set, every loaded table is hard-filtered
        to those LLCs before any generated SQL runs.

        Returns:
          sql       : SQL that was executed (or None)
          columns   : result column names
          rows      : result rows (list of tuples)
          answer    : natural-language answer
          reasoning : one-sentence explanation of query approach
        """
        result = self._generate_sql(question, allowed_llcs=allowed_llcs)
        sql = result.get("sql")
        reasoning = result.get("reasoning", "")

        if not sql:
            return {
                "sql": None,
                "columns": [],
                "rows": [],
                "answer": ("That question doesn't map to a query over the portfolio "
                           "databases. Try asking about specific invoices, sites, "
                           "tickets or amounts."),
                "reasoning": reasoning,
            }

        try:
            columns, rows = self._execute(sql, allowed_llcs=allowed_llcs)
        except Exception as e:
            logger.error(f"SQL execution failed: {e}\nSQL: {sql}")
            return {
                "sql": sql,
                "columns": [],
                "rows": [],
                "answer": f"SQL execution error: {e}",
                "reasoning": reasoning,
            }

        answer = self._synthesize(question, columns, rows, sql)

        # RAG: save successful (question, SQL) pairs for future retrieval.
        # S1: NEVER persist the synthesized answer — it carries row-level LLC
        # data, and the RAG store is shared across users. The question/SQL
        # are the reusable "pattern" and stay; content is capped and the
        # caller's scope is recorded so retrieval is isolated per user.
        try:
            from core.vector_store import get_vector_store, scope_key_for_allowed_llcs
            get_vector_store().upsert(
                "sql_query",
                f"Q: {question}\nSQL:\n{sql}"[:2000],
                {"question": question, "sql": sql},
                scope_key=scope_key_for_allowed_llcs(allowed_llcs),
            )
        except Exception:
            pass  # non-blocking

        return {
            "sql": sql,
            "columns": columns,
            "rows": rows,
            "answer": answer,
            "reasoning": reasoning,
        }
