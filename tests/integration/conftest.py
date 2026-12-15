"""
Integration-test fixtures for the Flask dashboard.

Strategy:
  - Import dashboard/app.py with DASHBOARD_REQUIRE_AUTH=0 so all routes
    are accessible without a real login.
  - Connect to the TEST Docker PostgreSQL, 127.0.0.1:15434 by default
    (docker-compose.test.yml, compose project `sipp-office-manager-test`,
    volume `postgres_test_data`). Requires:
        docker compose -f docker-compose.test.yml up -d
    These tests INSERT and DELETE rows, so the default must never be the live
    stack on 15433 — it previously was, which meant every documented
    integration run wrote to the tenant database. Override with SIPP_TEST_DB_PORT
    when you deliberately want a different stack; identify the stack you landed
    on by volume + `site_registry` count, never by port (see CLINE.md).
  - Patch call_gemini_json / call_gemini_text so no LLM credits are spent.
  - The Flask test client sends requests directly to the WSGI app — no network.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

# ── Env vars must be set BEFORE dashboard/app.py is imported ─────────────────
os.environ.setdefault("DASHBOARD_SECRET_KEY", "integration-test-secret-key")
os.environ.setdefault("DASHBOARD_API_KEY",    "test-api-key")
os.environ.setdefault("DASHBOARD_REQUIRE_AUTH", "0")

# Test Docker Postgres (docker-compose.test.yml publishes 15434; the live stack
# owns 15433 and must not be written by tests).
#
# DUAL-TARGET: this suite is bucket C (it INSERT/DELETEs — see the writes gate
# below), so under `SIPP_TEST_TARGET=cloud` it must NOT clobber the cloud DB
# resolution with the 15434 local stack; the gate drops the whole suite unless
# `--allow-cloud-writes` is explicitly given. Only the local path pins the env.
from tests.target import current_target as _current_target  # noqa: E402

if _current_target() == "local":
    TEST_DB_PORT = os.environ.get("SIPP_TEST_DB_PORT", "15434")
    os.environ["DB_HOST"]     = "127.0.0.1"
    os.environ["DB_PORT"]     = TEST_DB_PORT
    os.environ["DB_USER"]     = "sipp_app"
    os.environ["DB_PASSWORD"] = "sipp_local"
else:
    # Cloud target: leave DB env alone — tests/target.py + the cloud_db fixture
    # own resolution. The writes gate still refuses to run without the flag.
    TEST_DB_PORT = os.environ.get("SIPP_TEST_DB_PORT", "15434")


def _postgres_reachable() -> bool:
    try:
        import psycopg2
        conn = psycopg2.connect(
            host="127.0.0.1", port=int(TEST_DB_PORT), dbname="office_manager_db",
            user="sipp_app", password="sipp_local", connect_timeout=3,
        )
        conn.close()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session", autouse=True)
def _dual_target_write_gate():
    """Bucket C gate (§6): this suite INSERT/DELETEs dashboard rows, so under
    `SIPP_TEST_TARGET=cloud` it skips unless `--allow-cloud-writes` was passed.
    No per-table sign-off is granted today (docs/internal/CLINE_PROMPT_DUAL_TARGET_TESTS.md §9),
    so under cloud this is, in practice, always a named skip — never a silent
    write into production. Under local it is a no-op.
    """
    from tests.target import assert_writes_allowed
    assert_writes_allowed(
        "integration suite INSERT/DELETEs in dashboard tables "
        "(dashboard_users etc.)"
    )
    yield


@pytest.fixture(scope="session")
def flask_app():
    """Flask app with auth off, real local Postgres. The LLM is mocked per
    test by `_mocked_llm_for_app_tests`, not here — see that fixture."""
    if not _postgres_reachable():
        pytest.skip(
            "Local Docker Postgres not reachable — run: docker compose up -d postgres"
        )

    from dashboard.app import app as _app
    _app.config["TESTING"] = True
    _app.config["WTF_CSRF_ENABLED"] = False
    _app.config["SERVER_NAME"] = None
    yield _app


@pytest.fixture(autouse=True)
def _mocked_llm_for_app_tests(request):
    """Mock the Gemini helpers for a test that uses the app, and only for it.

    These patches used to be held open by the SESSION-scoped `flask_app`, so
    after the first integration test every later test in the process, every
    unit test included, got this canned review back from
    `call_gemini_json` (2026-11-30:
    `test_llm_task_config::test_task_call_does_not_mutate_the_shared_client_model`
    passed alone and failed in `pytest tests/`). Patching module attributes at
    call time needs nothing at import, so a per-test patch loses nothing.
    """
    if "flask_app" not in request.fixturenames:
        yield
        return
    with patch("core.gemini_helper.call_gemini_json",
               return_value={"result": "ok", "headline": "Test run OK",
                             "status": "success", "key_findings": [],
                             "action_required": False, "action_items": [],
                             "risk_level": "low", "full_summary": ""}), \
         patch("core.gemini_helper.call_gemini_text", return_value="mocked LLM text"):
        yield


@pytest.fixture()
def client(flask_app):
    """Fresh test client per test (stateless — no session between tests)."""
    with flask_app.test_client() as c:
        yield c


@pytest.fixture()
def auth_headers():
    """Headers that satisfy API-key auth when DASHBOARD_REQUIRE_AUTH=0."""
    return {"X-API-Key": "test-api-key", "Content-Type": "application/json"}


@pytest.fixture(scope="session", autouse=True)
def _cleanup_test_users():
    """Remove any test users created during the integration test session.

    Two bugs made this a silent no-op from the day it was written (fixed
    2026-08-12), and their combined effect was a test that passed exactly ONCE
    per database and failed on every run after:

      * **No ``conn.commit()``.** ``get_connection`` is not autocommit, so the
        DELETE was rolled back when the context manager closed. The same class
        of silent rollback CLAUDE.md records for DDL under the wrong role.
      * **A blanket ``except Exception: pass``** on top of it, so even a
        permission error or a missing table said nothing.

    ``test_create_user_success`` then asserted ``201`` and got ``409 CONFLICT``
    from the row the previous run had left behind. It only ever looked correct
    because a fresh database has no leftovers — the same reason a
    ``--dry-run`` green tells you nothing about the write path.
    """
    yield
    try:
        from db.connection import get_connection
        with get_connection("office_manager") as conn:
            conn.execute(
                "DELETE FROM dashboard_users WHERE email LIKE %s",
                ("%_integration@example.com",),
            )
            conn.commit()
    except Exception as exc:
        # Do not raise at teardown — that would mask the real test results —
        # but never swallow it silently either: an uncleaned database makes the
        # NEXT run fail somewhere unrelated.
        print(f"\n[cleanup] WARNING: could not remove integration test users: "
              f"{exc}\nRun manually: DELETE FROM dashboard_users WHERE email "
              f"LIKE '%_integration@example.com';")
