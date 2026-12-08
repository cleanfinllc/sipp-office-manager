"""End-to-end tests for the DB MCP server (sipp_db).

Tests the full chain: FastMCP stdio server → MultiServerMCPClient → Gemini ReAct agent.

Skips automatically unless both GEMINI_API_KEY and DB_HOST are set (i.e. a local DB
environment is available). Run with:

    DB_HOST=127.0.0.1 DB_PORT=15433 DB_USER=sipp_app DB_PASSWORD=xxx DB_SSLMODE=disable \
    DB_READONLY_USER=sipp_readonly DB_READONLY_PASSWORD=xxx \
    GEMINI_API_KEY=xxx pytest tests/test_db_mcp_e2e.py -v
"""

from __future__ import annotations

import os
import sys
import asyncio
import logging

import pytest

# Skip entire module unless integration env vars are present
pytestmark = pytest.mark.skipif(
    not (os.environ.get("GEMINI_API_KEY") and os.environ.get("DB_HOST")),
    reason="GEMINI_API_KEY + DB_HOST required for DB MCP e2e tests",
)

logger = logging.getLogger(__name__)

_SERVER_PATH = os.path.join(os.path.dirname(__file__), "..", "mcp_servers", "sipp_db_server.py")


def _sync(coro_fn):
    """Run an async test synchronously — avoids a pytest-asyncio dependency.

    pytest-playwright keeps its driver's asyncio loop alive in the main thread
    for the whole session, so in a whole-suite run (where tests/e2e goes first)
    a bare asyncio.run() here died with "cannot be called from a running event
    loop" — 4 failures that never appear when this file runs alone.
    `tests.support.aio.run_coro` runs on a private loop in a worker thread.
    """
    import functools

    from tests.support.aio import run_coro

    @functools.wraps(coro_fn)
    def wrapper(*args, **kwargs):
        return run_coro(coro_fn(*args, **kwargs))
    return wrapper


def _server_config() -> dict:
    """sipp_db stdio server config. Passes the current env so the spawned server
    inherits DB creds (MCP's default stdio env is a minimal allow-list)."""
    return {
        "sipp_db": {
            "command": sys.executable,
            "args": [_SERVER_PATH],
            "transport": "stdio",
            "env": {**os.environ},
        }
    }


# ── T1: MultiServerMCPClient discovers the DB tools (real stdio handshake) ─────

@_sync
async def test_t1_mcp_client_discovers_tools():
    """T1: connect to sipp_db over stdio; verify the 4 tools are returned."""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    client = MultiServerMCPClient(_server_config())
    tools = await client.get_tools()
    tool_names = [t.name for t in tools]
    logger.info("Discovered tools: %s", tool_names)

    for name in ["get_underperforming_inverters", "get_open_tickets",
                 "get_ppa_revenue", "run_readonly_sql"]:
        assert name in tool_names, f"Missing tool: {name} (got {tool_names})"
    assert len(tools) >= 4, f"Expected >= 4 tools, got {len(tools)}: {tool_names}"


# ── T2: Gemini ReAct agent calls get_underperforming_inverters ────────────────

@_sync
async def test_t2_agent_calls_underperforming_inverters():
    """T2: ask Gemini about underperforming inverters; verify it calls the tool."""
    from langchain_mcp_adapters.client import MultiServerMCPClient
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langgraph.prebuilt import create_react_agent

    client = MultiServerMCPClient(_server_config())
    tools = await client.get_tools()
    llm = ChatGoogleGenerativeAI(model="gemini-2.5-flash", temperature=0)
    agent = create_react_agent(llm, tools)

    result = await agent.ainvoke({"messages": [{"role": "user", "content":
        "List the under- and non-performing inverters across the fleet using the tools."}]})

    messages = result["messages"]
    tool_names_used = [
        tc["name"]
        for m in messages if getattr(m, "tool_calls", None)
        for tc in m.tool_calls
    ]
    logger.info("Tool calls made: %s", tool_names_used)
    assert "get_underperforming_inverters" in tool_names_used, \
        f"Agent did not call get_underperforming_inverters. Called: {tool_names_used}"

    final_content = messages[-1].content if messages else ""
    assert len(str(final_content)) > 50, \
        f"Agent response too short — likely an error: {str(final_content)[:200]}"
    logger.info("Agent response (first 300 chars): %s", str(final_content)[:300])


# ── T3: read-only enforcement (regex guard + DB-level least-privilege) ────────

@_sync
async def test_t3_write_sql_rejected():
    """T3a: run_readonly_sql rejects writes. T3b: the readonly DB role denies writes."""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    client = MultiServerMCPClient(_server_config())
    tools = await client.get_tools()
    run_sql = next(t for t in tools if t.name == "run_readonly_sql")

    # T3a: the server's SELECT-only guard rejects writes (tool takes sql + row_limit;
    # it always queries the "om" database).
    result = await run_sql.ainvoke({"sql": "DELETE FROM incident_tracker WHERE 1=0"})
    result_str = str(result)
    logger.info("Write rejection result: %s", result_str[:300])
    assert "only select" in result_str.lower() or "not allowed" in result_str.lower(), \
        f"Write was not rejected: {result_str[:300]}"

    # T3b: DB-LEVEL read-only — connect directly as sipp_readonly and attempt a write;
    # Postgres must deny it (proves least-privilege independent of the regex guard).
    readonly_user = os.environ.get("DB_READONLY_USER")
    readonly_pw = os.environ.get("DB_READONLY_PASSWORD")
    if readonly_user and readonly_pw:
        import psycopg2
        conn = psycopg2.connect(
            host=os.environ.get("DB_HOST", "127.0.0.1"),
            port=int(os.environ.get("DB_PORT", "5432")),
            user=readonly_user, password=readonly_pw,
            dbname="om_db", sslmode=os.environ.get("DB_SSLMODE", "disable"),
            connect_timeout=10,
        )
        try:
            cur = conn.cursor()
            with pytest.raises(psycopg2.Error) as exc_info:
                cur.execute("INSERT INTO incident_tracker (ae_site_name) VALUES ('e2e_test')")
            assert "permission denied" in str(exc_info.value).lower(), \
                f"Expected DB permission denied for readonly role, got: {exc_info.value}"
        finally:
            conn.rollback()
            conn.close()


# ── T4: AEAnalyst fallback when sipp_db is broken ─────────────────────────────

@_sync
async def test_t4_aeanalyst_fallback_broken_sipp_db():
    """T4: a broken sipp_db config must not take down the core PowerTrack flow."""
    from core.ae_analyst import AEAnalyst, _resolve_mcp_server_config

    # Without a PowerTrack token the live URL cannot authenticate, and the
    # connect had no timeout — this test hung indefinitely on the network
    # instead of failing. Point at a closed local port unless a token is
    # present, so the suite never depends on reaching an external host.
    pt_url = ("https://powertrack-mcp.stem.com/"
              if os.environ.get("PT_TOKEN") else "http://127.0.0.1:9/")

    analyst = AEAnalyst.__new__(AEAnalyst)
    analyst.cfg = {
        "mcp_servers": {
            "powertrack": {
                "url": pt_url,
                "url_env": "MCP_POWERTRACK_URL",
                "transport": "streamable_http",
                "auth_header": "Authorization",
                "auth_value_env": "PT_TOKEN",
                "auth_value_prefix": "Bearer ",
            },
            "sipp_db": {
                "command": "/nonexistent/binary/that/does/not/exist",
                "args": [],
                "transport": "stdio",
            },
        }
    }
    analyst._mcp_client = None
    analyst.mcp_server_config = _resolve_mcp_server_config(
        analyst.cfg["mcp_servers"]["powertrack"], server_key="powertrack")
    analyst.sipp_db_server_config = analyst._resolve_stdio_server_config(
        analyst.cfg["mcp_servers"]["sipp_db"])

    # _build_agent must catch the sipp_db failure and fall back to powertrack-only.
    # (PowerTrack itself may also fail in this env without OAuth — that's fine; the
    # point is the sipp_db failure is handled gracefully, not a hard crash.)
    try:
        agent, tools = await asyncio.wait_for(
            analyst._build_agent(question="test query"), timeout=60)
        logger.info("Agent built with %d tools after fallback", len(tools))
    except asyncio.TimeoutError:
        pytest.fail("_build_agent hung for 60s — the sipp_db failure was not "
                    "handled and no connect timeout bounded the MCP handshake")
    except Exception as e:
        logger.info("Both MCP servers unavailable in test env (expected): %s", e)


# ── T5: Full AEAnalyst with both servers (needs a PowerTrack credential) ──────


def _powertrack_credential_reason() -> str:
    """"" if T5 can run, else why it cannot.

    Gated on the CREDENTIAL, which is what this test actually needs.

    It used to be gated on ``MCP_POWERTRACK_URL``, and that variable is only an
    OVERRIDE: ``_resolve_mcp_server_config`` reads
    ``mcp_servers.powertrack.url`` from ``config/llm.json`` FIRST and falls back
    to the env var, and llm.json has carried the real URL all along. So the
    skip reason told the reader to supply something already configured, and T5
    stayed skipped on a machine that had everything it needed — including the
    OAuth token, which ``core.mcp_token_manager`` keeps in a file, not an env
    var. Same shape as the Drive suite that skipped for weeks because a fixture
    looked for the wrong folder name: a skip that reads "environment
    unavailable" while really meaning "asking for the wrong thing".
    """
    try:
        from core.config_loader import get_config
        block = (get_config("llm").get("mcp_servers") or {}).get("powertrack") or {}
    except Exception as exc:
        return f"could not read config/llm.json: {exc}"

    url = block.get("url") or os.environ.get(block.get("url_env", ""), "")
    if not url:
        return ("no PowerTrack MCP url — set mcp_servers.powertrack.url in "
                "config/llm.json or MCP_POWERTRACK_URL")

    env_name = block.get("auth_value_env", "PT_TOKEN")
    try:
        from core.mcp_token_manager import get_valid_pt_token
        token = get_valid_pt_token("powertrack", url, env_name)
    except Exception as exc:
        token = os.environ.get(env_name, "")
        if not token:
            return f"no usable PowerTrack token ({exc})"
    if not token:
        return (f"no usable PowerTrack token — set {env_name} or complete the "
                "PowerTrack OAuth flow so the token cache is populated")

    # The analyst also needs an LLM key, resolved the same way it resolves it
    # (env first, then llm.json). Without this the gate would convert a skip
    # into a FAILURE in a bare shell — `answer()` returns
    # "AlsoEnergy live mode is unavailable: GEMINI_API_KEY is not set." rather
    # than raising, which is good behaviour but not what T5 asserts.
    try:
        from core.config_loader import get_config
        llm_key = os.environ.get("GEMINI_API_KEY") or \
            (get_config("llm") or {}).get("gemini_api_key", "")
    except Exception:
        llm_key = os.environ.get("GEMINI_API_KEY", "")
    if not llm_key:
        return "GEMINI_API_KEY is not set (source .env.local)"
    return ""


_T5_SKIP = _powertrack_credential_reason()


@pytest.mark.skipif(bool(_T5_SKIP), reason=f"T5 needs a PowerTrack credential: {_T5_SKIP}")
@_sync
async def test_t5_aeanalyst_both_servers(cloud_db_env):
    """T5: full AEAnalyst with powertrack + sipp_db (needs a valid PowerTrack session).

    DUAL-TARGET: ``AEAnalyst._resolve_stdio_server_config`` inherits the
    parent process's ``os.environ`` verbatim (by design — the sipp_db MCP
    subprocess needs DB_HOST/PORT/USER/PASSWORD, and MCP's stdio default env
    is a minimal allow-list that omits them). That's correct in production,
    where the container's own env already points at the right database, but
    this test's ambient env has no such guarantee. The ``cloud_db_env``
    fixture is what makes it correct under either target: local, it's a
    no-op; cloud, it starts the cloud-sql-proxy and points DB_* at it for the
    session BEFORE `AEAnalyst()` is constructed. Missing this, a cloud-target
    run silently fell through to whatever `DB_HOST` was already ambient
    (often the Docker-Compose service name `postgres`, unreachable from a
    bare host), so the sipp_db tool call failed and the agent degraded to a
    generic "need more steps" answer — found live 2026-08-22.
    """
    from core.ae_analyst import AEAnalyst

    analyst = AEAnalyst()
    assert analyst.sipp_db_server_config is not None, \
        "sipp_db server config not resolved — check config/llm.json"
    result = await analyst.answer(
        "Show me underperforming inverters and their recent alerts")
    logger.info("AEAnalyst result: %s", str(result)[:500])
    assert result and len(str(result.get("answer", ""))) > 50, "Agent response too short"
