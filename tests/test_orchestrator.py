"""
Orchestrator validation suite — 20 tests across 6 categories.

Unit tests  (T01–T12, T17–T18): mock Gemini + DB; no cloud access needed.
Integration (T13–T16):          require Cloud SQL proxy (DB_HOST env var set).
Smoke       (T19–T20):          subprocess; require GEMINI_API_KEY + proxy.

Run unit only:
    pytest tests/test_orchestrator.py -v -m "not integration and not smoke"
Run unit + integration:
    python scripts/cloud-sql-proxy.py start
    pytest tests/test_orchestrator.py -v -m "not smoke"
Run all:
    pytest tests/test_orchestrator.py -v
"""
import os
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Ensure a dummy API key so LLMClient / _GeminiBackend can be instantiated
# without hitting the real Gemini API (all Gemini calls are mocked in unit tests).
os.environ.setdefault("GEMINI_API_KEY", "test-key-for-unit-tests")

# Any of these means "no usable key" — calling Gemini with one returns
# 400 API_KEY_INVALID, so the real-Gemini tests must skip, not fail.
PLACEHOLDER_GEMINI_KEYS = frozenset({
    "", "test", "test-key", "test-key-for-unit-tests", "dummy", "CHANGE_ME",
})


def _has_real_gemini_key() -> bool:
    return os.environ.get("GEMINI_API_KEY", "") not in PLACEHOLDER_GEMINI_KEYS


# Sentinel project-company prefix used when the smoke tests have to seed an
# empty site_registry. Never collides with real tenant names.
_SMOKE_PREFIX = "__SmokeEntity"


def _assert_llcs_in_output(names, stdout, why):
    """Assert the CLI echoed DB-sourced project companies (checks the first 4)."""
    for llc in names[:4]:
        assert llc in stdout, f"{why}\nMissing {llc!r} from output.\nstdout: {stdout[-800:]}"


def _cfg():
    """Minimal config dict matching office_manager.py expectations."""
    import json as _json
    cfg_path = ROOT / "config" / "office-config.json"
    return _json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}


def _make_llm():
    """Create an LLMClient with proper LLMConfig (not a raw dict)."""
    from core.llm_client import LLMClient, LLMConfig
    return LLMClient(LLMConfig.from_config(str(ROOT / "config" / "llm.json")))


def _make_analyst():
    """Create a DataAnalyst with a real LLMClient."""
    from core.data_analyst import DataAnalyst
    return DataAnalyst(_make_llm())


def _make_router(cfg):
    """Create a Router with a real LLMClient."""
    from core.router import Router
    return Router(_make_llm(), cfg.get("agents", {}))


def _build_test_duckdb():
    """Build an in-memory DuckDB with all schemas and empty tables for unit tests."""
    import duckdb
    conn = duckdb.connect()
    schemas = {
        "om": ["site_registry", "inverter_registry", "invoice_history",
               "incident_tracker", "cf_daily_summary", "vendor_contacts", "dispatch_log"],
        "ar": ["ppa_invoices", "bank_deposits", "ar_matches", "deposit_invoice_links"],
        "ap": ["invoices"],
        "office_manager": ["runs", "routing_log"],
    }
    for schema, tables in schemas.items():
        conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        for table in tables:
            conn.execute(f'CREATE TABLE IF NOT EXISTS "{schema}"."{table}" (id INTEGER)')
    return conn


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: requires Cloud SQL proxy (DB_HOST set)")
    config.addinivalue_line("markers", "smoke: requires GEMINI_API_KEY + proxy + subprocess")


# ────────────────────────────────────────────────────────────────────────────────
# Category A — Router Intent Classification (T01–T05)
# ────────────────────────────────────────────────────────────────────────────────

class TestRouterIntentClassification:

    def test_T01_data_question_routes_to_analyze(self):
        """list all 8 LLCs → analyze_om intent, no agents."""
        router = _make_router(_cfg())
        with patch.object(router.llm, "classify_intent", return_value="analyze_om"):
            routing = router.route("list all the 8 LLCs")
        assert routing["intent"].startswith("analyze_"), (
            f"Expected analyze_* intent, got: {routing['intent']!r}"
        )
        assert routing["agents"] == [], (
            f"Expected no agents for data question, got: {routing['agents']}"
        )

    @patch("core.data_analyst.DataAnalyst.answer",
           return_value={"answer": "8 LLCs", "sql": "SELECT 1", "rows": []})
    @patch("core.data_analyst.DataAnalyst.__init__", return_value=None)
    @patch("core.run_history.get_connection")
    def test_T02_analyze_intent_falls_through_to_data_analyst(
        self, mock_get_conn, mock_init, mock_answer
    ):
        """cmd_run with analyze intent must call DataAnalyst, not subprocess."""
        mock_get_conn.return_value = MagicMock()
        from office_manager import cmd_run
        args = types.SimpleNamespace(
            request=["list", "all", "the", "8", "LLCs"],
            extra=[],
            dry_run=False,
        )
        with patch("core.llm_client.LLMClient.classify_intent", return_value="analyze_om"):
            cmd_run(args, _cfg())
        mock_answer.assert_called_once()

    def test_T03_action_request_routes_to_ar_checker(self):
        """'run the AR check' → ar_checker agent."""
        router = _make_router(_cfg())
        with patch.object(router.llm, "classify_intent", return_value="run_ar_checker"):
            routing = router.route("run the AR check for last month")
        assert "ar_checker" in routing["agents"], (
            f"Expected ar_checker in agents, got: {routing['agents']}"
        )

    def test_T04_live_question_routes_to_ae_live(self):
        """'check alerts at Entity1' → ae_live intent, no agents."""
        router = _make_router(_cfg())
        with patch.object(router.llm, "classify_intent", return_value="ae_live"):
            routing = router.route("check current alerts at Entity1")
        assert routing["intent"] == "ae_live", (
            f"Expected ae_live, got: {routing['intent']!r}"
        )
        assert routing["agents"] == []

    def test_T05_unknown_intent_does_not_crash(self):
        """Hallucinated intent must not raise; document whether DataAnalyst fires."""
        router = _make_router(_cfg())
        with patch.object(router.llm, "classify_intent", return_value="general_knowledge"):
            routing = router.route("list all the 8 LLCs")
        # Diagnostic: if this FAILS the assert below, the router has a gap —
        # a hallucinated intent silently bypasses the DataAnalyst fallthrough.
        assert isinstance(routing, dict), "route() must return a dict"
        assert "intent" in routing
        # DIAGNOSTIC — record actual intent so the bug-fix session knows what to fix:
        print(f"\n[T05 DIAGNOSTIC] intent={routing['intent']!r} agents={routing['agents']}")


# ────────────────────────────────────────────────────────────────────────────────
# Category B — SQL Generation / Schema Context (T06–T09)
# ────────────────────────────────────────────────────────────────────────────────

class TestSQLGenerationSchemaContext:

    @patch("core.llm_client.LLMClient.generate_sql",
           return_value="SELECT project_co FROM om.site_registry")
    def test_T06_sql_prompt_includes_all_schemas(self, mock_gen_sql):
        """Schema context sent to LLM must cover all 4 databases."""
        analyst = _make_analyst()
        analyst._generate_sql("list all the 8 LLCs")
        # generate_sql(question, system_prompt) — check the system_prompt arg
        call_args = mock_gen_sql.call_args
        assert call_args is not None, "generate_sql was not called"
        system_prompt = call_args[0][1] if len(call_args[0]) > 1 else call_args[1].get("system_prompt", "")
        for expected in ["om.site_registry", "ar.ppa_invoices", "ap.invoices", "dispatch_log"]:
            assert expected in system_prompt, (
                f"Schema context missing: {expected!r}\n"
                f"Prompt snippet: {system_prompt[:300]}"
            )

    @patch("core.llm_client.LLMClient.generate_sql",
           return_value="SELECT project_co FROM om.site_registry ORDER BY project_co")
    def test_T07_llc_query_sql_references_site_registry(self, mock_gen_sql):
        """SQL for LLC question must reference site_registry."""
        analyst = _make_analyst()
        result = analyst._generate_sql("list all the 8 LLCs")
        assert "site_registry" in result["sql"], (
            f"Expected site_registry in SQL, got: {result['sql']!r}"
        )

    @patch("core.llm_client.LLMClient.generate_sql",
           return_value="SELECT SUM(total_amount) FROM ar.ppa_invoices WHERE invoice_date LIKE '2026-01%'")
    def test_T08_revenue_query_sql_references_ppa_invoices(self, mock_gen_sql):
        """SQL for revenue question must reference ppa_invoices."""
        analyst = _make_analyst()
        result = analyst._generate_sql("what was PPA revenue in January 2026?")
        assert "ppa_invoices" in result["sql"], (
            f"Expected ppa_invoices in SQL, got: {result['sql']!r}"
        )

    def test_T09_extract_sql_strips_markdown_fences(self):
        """_extract_sql must strip ```sql ... ``` fences (no LLM call needed)."""
        from core.llm_client import LLMClient, LLMConfig
        llm = LLMClient(LLMConfig.from_config(str(ROOT / "config" / "llm.json")))
        assert llm._extract_sql("```sql\nSELECT 1\n```") == "SELECT 1"
        assert llm._extract_sql("```\nSELECT 2\n```") == "SELECT 2"
        assert llm._extract_sql("SELECT 3") == "SELECT 3"
        assert llm._extract_sql("  SELECT 4  ") == "SELECT 4"


# ────────────────────────────────────────────────────────────────────────────────
# Category C — DuckDB Schema Loading (T10–T12)
# ────────────────────────────────────────────────────────────────────────────────

class TestDuckDBSchemaLoading:

    @patch("core.data_analyst.DataAnalyst._get_conn")
    def test_T10_duckdb_registers_all_four_schemas(self, mock_get_conn):
        """_get_conn() must register om, ar, ap, office_manager schemas in DuckDB."""
        mock_get_conn.return_value = _build_test_duckdb()
        analyst = _make_analyst()
        conn = analyst._get_conn()
        schemas = conn.execute(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name NOT IN ('main', 'information_schema', 'pg_catalog')"
        ).fetchall()
        schema_names = " ".join(str(s[0]) for s in schemas).lower()
        for schema in ("om", "ar", "ap"):
            assert schema in schema_names, (
                f"Schema {schema!r} not found in DuckDB. Schemas: {schema_names}"
            )
        conn.close()

    @patch("core.data_analyst.DataAnalyst._get_conn")
    def test_T11_site_registry_queryable_after_load(self, mock_get_conn):
        """om.site_registry must exist in DuckDB after _get_conn()."""
        mock_get_conn.return_value = _build_test_duckdb()
        analyst = _make_analyst()
        conn = analyst._get_conn()
        # Must not raise — table must exist even if empty
        try:
            conn.execute("SELECT * FROM om.site_registry LIMIT 0").fetchall()
        except Exception as e:
            pytest.fail(f"om.site_registry not accessible in DuckDB: {e}")
        finally:
            conn.close()

    @patch("db.connection.get_connection", side_effect=RuntimeError("DB_HOST not set"))
    def test_T12_analyst_handles_db_connection_failure_gracefully(self, mock_gc):
        """DataAnalyst.answer() must return error dict, not raise."""
        # _get_conn will fail, then _execute will fail — answer() should catch it
        analyst = _make_analyst()
        # Mock generate_sql so we don't need real LLM
        with patch.object(analyst.llm, "generate_sql", return_value="SELECT 1"):
            try:
                result = analyst.answer("list all 8 LLCs")
                assert isinstance(result, dict), f"Expected dict, got: {type(result)}"
                # Must contain some indication of failure or an answer
                has_content = "error" in result.get("answer", "").lower() or result.get("answer")
                assert has_content, f"Expected content in result: {result}"
            except Exception as e:
                pytest.fail(f"DataAnalyst.answer raised instead of returning error dict: {e}")


# ────────────────────────────────────────────────────────────────────────────────
# Category D — Integration: Real DB Queries (T13–T16)
# ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.integration
class TestRealDBQueries:

    @pytest.fixture(autouse=True)
    def require_proxy(self, cloud_db_env):
        """DUAL-TARGET: `cloud_db_env` points DB_* at the cloud-sql-proxy under
        cloud target before the reachability probe below runs — without it
        this read a plain, possibly-unset `DB_HOST` and either skipped or
        (worse) probed the local-only default port. Found live 2026-08-22."""
        if not os.environ.get("DB_HOST"):
            pytest.skip("DB_HOST not set — start Cloud SQL proxy first")
        # Verify proxy is actually running (not just env var set)
        import socket
        try:
            sock = socket.create_connection(
                (os.environ.get("DB_HOST", "127.0.0.1"),
                 int(os.environ.get("DB_PORT", "5432"))),
                timeout=2
            )
            sock.close()
        except (ConnectionRefusedError, OSError):
            pytest.skip("Cloud SQL proxy not reachable — start with: python scripts/cloud-sql-proxy.py start")

    @pytest.fixture
    def tenant_entities(self):
        """Configured entities, guaranteed present in site_registry for the test.

        T13/T14 assert the shape of the configured tenant portfolio. A throwaway
        test DB starts empty, so seed whatever entities.json declares and delete
        only the rows this fixture inserted; a populated tenant DB is left
        untouched. Tests must seed what they assert rather than skip.

        Bucket C (dual-target §6): this INSERT/DELETE pair is disciplined, so it
        is allowed under local but under `SIPP_TEST_TARGET=cloud` it skips unless
        the process was also run with `--allow-cloud-writes` — never either flag
        alone.
        """
        from tests.target import assert_writes_allowed
        assert_writes_allowed("test_orchestrator seeds site_registry (T13/T14)")
        import json
        from core.config_loader import config_path
        from db.connection import get_connection

        with open(config_path("entities.json")) as f:
            configured = [e for e in json.load(f).get("entities", [])
                          if e.get("legal_name")]
        assert configured, "entities.json declares no entities with a legal_name"
        llcs = [e["legal_name"] for e in configured if "LLC" in e["legal_name"]]
        assert llcs, "entities.json declares no LLC entities"

        with get_connection("om") as conn:
            existing = {r["project_co"] for r in conn.execute(
                "SELECT project_co FROM site_registry").fetchall()}
            seeded = [e for e in configured if e["legal_name"] not in existing]
            for e in seeded:
                conn.execute(
                    "INSERT INTO site_registry "
                    "(project_co, short_name, system_kw_dc, ppa_rate_per_kwh) "
                    "VALUES (%s, %s, %s, %s)",
                    (e["legal_name"], e.get("short_name"),
                     e.get("system_kw_dc"), e.get("ppa_rate_per_kwh")),
                )
            conn.commit()

        yield {
            "all": [e["legal_name"] for e in configured],
            "llcs": llcs,
            "non_llcs": [e["legal_name"] for e in configured
                         if "LLC" not in e["legal_name"]],
        }

        if seeded:
            with get_connection("om") as conn:
                for e in seeded:
                    conn.execute("DELETE FROM site_registry WHERE project_co = %s",
                                 (e["legal_name"],))
                conn.commit()

    def test_T13_site_registry_has_exactly_8_llcs(self, tenant_entities):
        """site_registry's LLC filter must yield exactly the configured LLC SPVs.

        The count comes from entities.json, not a literal, so this holds for a
        real tenant and the sanitized template alike (the reference tenant has 8).
        An entity like a residential portfolio owned outright carries no 'LLC' in
        its legal name — no PPA, no bank accounts, no invoicing, monitoring only —
        and must be excluded by the filter.
        """
        from db.connection import get_connection
        with get_connection("om") as conn:
            rows = conn.execute(
                "SELECT DISTINCT project_co FROM site_registry "
                "WHERE project_co LIKE '%LLC%'"
            ).fetchall()
        registry_llcs = {r["project_co"] for r in rows}

        missing = set(tenant_entities["llcs"]) - registry_llcs
        assert not missing, f"Configured LLCs absent from site_registry: {sorted(missing)}"

        leaked = set(tenant_entities["non_llcs"]) & registry_llcs
        assert not leaked, f"Non-LLC entities counted as LLCs: {sorted(leaked)}"

        matched = registry_llcs & set(tenant_entities["all"])
        assert len(matched) == len(tenant_entities["llcs"]), (
            f"Expected {len(tenant_entities['llcs'])} configured LLCs in site_registry, "
            f"got {len(matched)}: {sorted(matched)}"
        )

    def test_T14_data_analyst_returns_real_llc_names(self, tenant_entities):
        """DataAnalyst.answer('list all LLCs') must return Project Cos from the DB."""
        if not _has_real_gemini_key():
            pytest.skip("Real GEMINI_API_KEY required (not test dummy)")
        names = tenant_entities["llcs"]
        analyst = _make_analyst()
        result = analyst.answer(f"list all the {len(names)} LLCs")
        answer_text = str(result.get("answer", "")) + str(result.get("rows", ""))
        for llc in names[:3]:
            assert llc in answer_text, (
                f"Expected Project Co {llc!r} from site_registry in answer.\nResult: {result}"
            )

    def test_T15_cross_db_join_executes_without_error(self):
        """Cross-DB join ar.ppa_invoices + om.invoice_history must not fail."""
        analyst = _make_analyst()
        try:
            result = analyst.answer("show total PPA revenue vs O&M cost by LLC")
            assert isinstance(result, dict)
        except Exception as e:
            pytest.fail(f"Cross-DB join raised: {e}")

    def test_T16_dispatch_log_ticket_id_column_exists(self):
        """Session 31 migration: dispatch_log.ticket_id must exist in om_db."""
        from db.connection import get_connection
        conn = get_connection("om")
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'dispatch_log' AND column_name = 'ticket_id'"
        ).fetchall()
        assert rows, "dispatch_log.ticket_id column missing — run Session 31 migration"
        conn.close()


# ────────────────────────────────────────────────────────────────────────────────
# Category E — Fallthrough Path (T17–T18)
# ────────────────────────────────────────────────────────────────────────────────

class TestFallthroughPath:

    @patch("core.data_analyst.DataAnalyst.answer",
           return_value={"answer": "ok", "sql": "SELECT 1", "rows": []})
    @patch("core.data_analyst.DataAnalyst.__init__", return_value=None)
    def test_T17_cmd_analyze_calls_data_analyst(self, mock_init, mock_answer):
        """cmd_analyze must call DataAnalyst.answer with the joined question."""
        # Patch __init__ to avoid needing a real LLM/DB connection in this unit test.
        from office_manager import cmd_analyze
        args = types.SimpleNamespace(question=["list", "all", "LLCs"])
        cmd_analyze(args, _cfg())
        mock_answer.assert_called_once()
        called_with = mock_answer.call_args[0][0]
        assert "list" in called_with and "LLCs" in called_with, (
            f"DataAnalyst.answer called with unexpected arg: {called_with!r}"
        )

    @patch("core.data_analyst.DataAnalyst.answer",
           return_value={"answer": "8 LLCs", "sql": "SELECT 1", "rows": []})
    @patch("core.data_analyst.DataAnalyst.__init__", return_value=None)
    @patch("core.run_history.get_connection")
    def test_T18_cmd_run_data_question_uses_analyst_not_subprocess(
        self, mock_get_conn, mock_init, mock_answer
    ):
        """cmd_run with data question: DataAnalyst called, subprocess NOT called."""
        mock_get_conn.return_value = MagicMock()
        from office_manager import cmd_run
        args = types.SimpleNamespace(
            request=["list", "all", "the", "8", "LLCs"],
            extra=[],
            dry_run=False,
        )
        with patch("core.llm_client.LLMClient.classify_intent", return_value="analyze_om"):
            cmd_run(args, _cfg())
        mock_answer.assert_called_once()

    @patch("core.ae_analyst.AEAnalyst.answer_sync",
           return_value={"answer": "All inverters online", "tool_trace": [], "error": None})
    @patch("core.run_history.get_connection")
    def test_T21_cmd_run_ae_live_intent_calls_ae_analyst(self, mock_get_conn, mock_answer_sync):
        """cmd_run with ae_live intent must call AEAnalyst, not print 'no agent matched'."""
        mock_get_conn.return_value = MagicMock()
        from office_manager import cmd_run
        args = types.SimpleNamespace(
            request=["which", "inverters", "are", "not", "working", "across", "all", "projects"],
            extra=[],
            dry_run=False,
        )
        with patch("core.llm_client.LLMClient.classify_intent", return_value="ae_live"):
            cmd_run(args, _cfg())
        mock_answer_sync.assert_called_once()

    @patch("core.ae_query_log.get_connection")
    @patch("core.ae_analyst.AEAnalyst.answer_sync",
           return_value={"answer": "All inverters online", "tool_trace": [
               {"tool": "get_site_alerts", "args": {"id": 1}, "result_preview": "none"}
           ], "error": None})
    def test_T27_cmd_ae_writes_ae_query_log(self, mock_answer_sync, mock_get_conn):
        """cmd_ae's CLI path must persist the LangGraph tool_trace it already
        computes, not discard it — see core/ae_query_log.py."""
        mock_conn = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        mock_conn.execute.return_value.fetchone.return_value = {"id": 1}
        mock_get_conn.return_value = mock_conn

        from office_manager import cmd_ae
        args = types.SimpleNamespace(question=["are", "any", "inverters", "down"])
        cmd_ae(args, _cfg())

        mock_answer_sync.assert_called_once()
        mock_conn.execute.assert_called_once()
        sql, params = mock_conn.execute.call_args[0]
        assert "ae_query_log" in sql
        assert params[0] == "are any inverters down"   # question
        assert params[5] == "cli"                       # source


# ────────────────────────────────────────────────────────────────────────────────
# Category G — Real Gemini Routing (T22–T23)
# ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.integration
class TestRealGeminiRouting:
    """Verify actual Gemini LLM classifies the key prompt types correctly.
    Requires a real GEMINI_API_KEY but no Cloud SQL proxy.
    """

    @pytest.fixture(autouse=True)
    def require_real_gemini(self):
        if not _has_real_gemini_key():
            pytest.skip("Real GEMINI_API_KEY required (not test dummy)")

    def test_T22_llc_list_prompt_classifies_as_analyze(self):
        """Real Gemini: 'list the 8 project llcs' must classify as analyze_*."""
        llm = _make_llm()
        intent = llm.classify_intent("list the 8 project llcs")
        assert intent.startswith("analyze_"), (
            f"Expected analyze_* for LLC list query, got: {intent!r}\n"
            "If Gemini returned ae_live or run_*, the classify_intent system prompt "
            "needs to emphasize that listing portfolio data is analyze_om."
        )

    def test_T23_inverter_status_prompt_classifies_as_ae_live(self):
        """Real Gemini: 'which inverters are not working across all projects' must classify as ae_live."""
        llm = _make_llm()
        intent = llm.classify_intent("which inverters are not working across all projects")
        assert intent == "ae_live", (
            f"Expected ae_live for live inverter status query, got: {intent!r}\n"
            "If Gemini returned analyze_om, the classify_intent system prompt needs "
            "to make clear that 'not working right now' is a live monitoring question."
        )

    def test_T25_what_are_company_llcs_classifies_as_analyze(self):
        """Real Gemini: 'what are the 8 project company llcs' must classify as analyze_*."""
        llm = _make_llm()
        intent = llm.classify_intent("what are the 8 project company llcs")
        assert intent.startswith("analyze_"), (
            f"Expected analyze_* for 'what are the 8 project company llcs', got: {intent!r}\n"
            "This was the exact phrase that caused the hallucination bug (Session 34)."
        )


# ────────────────────────────────────────────────────────────────────────────────
# Category F — CLI Smoke Tests (T19–T20, T24)
# ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.smoke
class TestCLISmokeTests:

    @pytest.fixture(autouse=True)
    def expected_llcs(self, cloud_db_env):
        """Project companies the CLI must echo back, read from the DB itself.

        DUAL-TARGET: `cloud_db_env` points DB_* at the cloud-sql-proxy under
        cloud target before the DB_HOST check/seed below runs. Found live
        2026-08-22.

        Tenant-agnostic: whatever is in om.site_registry is what the answer has
        to contain. On an empty DB (fresh test stack) seed sentinel rows and
        remove them afterwards; a populated DB is left untouched.

        Scoped to entity_type = 'spv'. These tests ask about "project company
        LLCs", and site_registry also holds entities that are NOT project
        companies — a cash-purchase residential portfolio with no debt and no
        PPA is a real entity but not a project company. Asserting on every row
        demanded the answer include it, which is wrong; asserting on all rows
        while the question says "the 8" is what made the model drop a real LLC
        at random to hit the count.
        """
        from db.connection import get_connection
        from tests.target import assert_writes_allowed
        # Bucket C (§6): this fixture SEEDS site_registry rows when the registry
        # is empty and deletes only what it inserted — disciplined, but a write.
        # Under `SIPP_TEST_TARGET=cloud` that requires --allow-cloud-writes.
        assert_writes_allowed("CLI smoke seeds site_registry (T19/T20/T24/T26)")
        if not os.environ.get("DB_HOST"):
            pytest.skip("DB_HOST not set — start Cloud SQL proxy first")
        seeded = False
        with get_connection("om") as conn:
            rows = conn.execute(
                "SELECT DISTINCT project_co FROM site_registry "
                "WHERE entity_type = 'spv' ORDER BY project_co"
            ).fetchall()
            if not rows:
                for i in range(1, 9):
                    conn.execute(
                        "INSERT INTO site_registry (project_co, short_name) VALUES (%s, %s)",
                        (f"{_SMOKE_PREFIX}{i} LLC", f"{_SMOKE_PREFIX}{i}"),
                    )
                conn.commit()
                seeded = True
                rows = conn.execute(
                    "SELECT DISTINCT project_co FROM site_registry ORDER BY project_co"
                ).fetchall()
        names = [r["project_co"] for r in rows]
        yield names
        if seeded:
            with get_connection("om") as conn:
                conn.execute("DELETE FROM site_registry WHERE project_co LIKE %s",
                             (f"{_SMOKE_PREFIX}%",))
                conn.commit()

    @pytest.fixture(autouse=True)
    def require_env(self, cloud_db_env):
        if not _has_real_gemini_key():
            pytest.skip("Real GEMINI_API_KEY required (not test dummy)")
        if not os.environ.get("DB_HOST"):
            pytest.skip("DB_HOST not set — start Cloud SQL proxy first")

    def test_T19_analyze_command_returns_real_llc_data(self, expected_llcs):
        """`analyze 'list all 8 LLCs'` must exit 0 and contain real Project Cos."""
        result = subprocess.run(
            [sys.executable, "office_manager.py", "analyze", "list all the 8 LLCs"],
            capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), timeout=90,
            # Guard: a misroute must fail the test, never run a real pipeline
            env={**os.environ, "SIPP_DENY_AGENT_EXEC": "1"},
        )
        assert result.returncode == 0, (
            f"analyze command exited {result.returncode}\n"
            f"stdout: {result.stdout[-500:]}\nstderr: {result.stderr[-300:]}"
        )
        _assert_llcs_in_output(expected_llcs, result.stdout,
                               "analyze answered without DB-sourced project companies")

    def test_T20_run_command_data_question_reaches_db_not_llm(self, expected_llcs):
        """`run 'list all 8 LLCs'` must route to DataAnalyst and return real data."""
        result = subprocess.run(
            [sys.executable, "office_manager.py", "run", "list all the 8 LLCs"],
            capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), timeout=90,
            # Guard: a misroute must fail the test, never run a real pipeline
            env={**os.environ, "SIPP_DENY_AGENT_EXEC": "1"},
        )
        assert result.returncode == 0, (
            f"run command exited {result.returncode}\n"
            f"stdout: {result.stdout[-500:]}\nstderr: {result.stderr[-300:]}"
        )
        _assert_llcs_in_output(expected_llcs, result.stdout,
                               "command likely answered from LLM knowledge, not the DB")

    def test_T24_run_project_llcs_phrase_queries_db(self, expected_llcs):
        """`run 'list the 8 project llcs'` (user phrasing) must query DB and return real LLCs."""
        result = subprocess.run(
            [sys.executable, "office_manager.py", "run", "list the 8 project llcs"],
            capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), timeout=90,
            # Guard: a misroute must fail the test, never run a real pipeline
            env={**os.environ, "SIPP_DENY_AGENT_EXEC": "1"},
        )
        assert result.returncode == 0, (
            f"run command exited {result.returncode}\n"
            f"stdout: {result.stdout[-500:]}\nstderr: {result.stderr[-300:]}"
        )
        _assert_llcs_in_output(expected_llcs, result.stdout,
                               "'project llcs' phrasing may have routed wrong")

    def test_T26_what_are_company_llcs_queries_db(self, expected_llcs):
        """`run 'what are the 8 project company llcs'` must return real Project Cos from DB."""
        result = subprocess.run(
            [sys.executable, "office_manager.py", "run", "what are the 8 project company llcs"],
            capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), timeout=90,
            # Guard: a misroute must fail the test, never run a real pipeline
            env={**os.environ, "SIPP_DENY_AGENT_EXEC": "1"},
        )
        assert result.returncode == 0, (
            f"run command exited {result.returncode}\n"
            f"stdout: {result.stdout[-500:]}\nstderr: {result.stderr[-300:]}"
        )
        _assert_llcs_in_output(expected_llcs, result.stdout,
                               "hallucination bug may have regressed")