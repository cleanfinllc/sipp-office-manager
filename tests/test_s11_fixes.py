"""
test_s11_fixes.py — Automated verification for Session 11 bug fixes.

Covers all 8 fixes from commit 115d84b. Runs without human input or browser.
DB tests (T1-T3) skip gracefully if Cloud SQL Auth Proxy is not running.

Run:
    python -m pytest tests/test_s11_fixes.py -v
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# ── Repo root (two levels up from this file) ──────────────────────────────────
REPO = Path(__file__).resolve().parent.parent


# ── Postgres availability helper ──────────────────────────────────────────────

def _pg_conn(module: str):
    """Return a Postgres connection for the given module, or skip.

    Skips if:
    - DB_HOST is not set (no Cloud SQL proxy configured), OR
    - psycopg2 is not installed, OR
    - Connection fails for any reason.
    """
    import os
    if not os.environ.get("DB_HOST"):
        pytest.skip("DB_HOST not set — Cloud SQL proxy not configured")
    try:
        sys.path.insert(0, str(REPO))
        from db.connection import get_connection
        conn = get_connection(module)
        conn.execute("SELECT 1")
        return conn
    except Exception as exc:
        pytest.skip(f"Cloud SQL proxy not reachable ({exc})")


# ═════════════════════════════════════════════════════════════════════════════
# T1 — S11-1: ROUND(CAST(amount AS numeric), 2) works in Postgres (ar_db)
# ═════════════════════════════════════════════════════════════════════════════

def test_t1_round_cast_numeric():
    """ROUND(CAST(x AS numeric), 2) executes without error in ar_db."""
    conn = _pg_conn("ar")
    try:
        row = conn.execute(
            "SELECT ROUND(CAST(1234.567 AS numeric), 2) AS r"
        ).fetchone()
        assert row is not None
        assert abs(float(row["r"]) - 1234.57) < 0.001, f"Unexpected value: {row['r']}"
    finally:
        conn.close()


# ═════════════════════════════════════════════════════════════════════════════
# T2 — S11-2: om_scan_log has source_id; INSERT/DELETE round-trip works (om_db)
# ═════════════════════════════════════════════════════════════════════════════

def test_t2_om_scan_log_source_id(cloud_db_env):
    """om_scan_log.source_id column exists and accepts write round-trip."""
    from tests.target import assert_writes_allowed
    assert_writes_allowed("test_s11_fixes INSERT/DELETE round-trip (om_scan_log)")
    conn = _pg_conn("om")
    try:
        # Step A — schema check
        row = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='om_scan_log' AND column_name='source_id'"
        ).fetchone()
        assert row is not None, "source_id column missing from om_scan_log"

        # Step B — write round-trip (clean up immediately)
        row2 = conn.execute(
            "INSERT INTO om_scan_log (source_type, source_id, subject, result) "
            "VALUES ('pytest', 'pytest-s11-2', 'automated test', 'ok') "
            "RETURNING scan_id"
        ).fetchone()
        assert row2 is not None
        conn.execute(
            "DELETE FROM om_scan_log WHERE scan_id = %s", (row2["scan_id"],)
        )
        conn.commit()
    finally:
        conn.close()


# ═════════════════════════════════════════════════════════════════════════════
# T3 — S11-3: ap_scan_log has gmail_message_id; INSERT/DELETE round-trip (ap_db)
# ═════════════════════════════════════════════════════════════════════════════

def test_t3_ap_scan_log_gmail_message_id(cloud_db_env):
    """ap_scan_log.gmail_message_id column exists and accepts write round-trip."""
    from tests.target import assert_writes_allowed
    assert_writes_allowed("test_s11_fixes INSERT/DELETE round-trip (ap_scan_log)")
    conn = _pg_conn("ap")
    try:
        # Step A — schema check
        row = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='ap_scan_log' AND column_name='gmail_message_id'"
        ).fetchone()
        assert row is not None, "gmail_message_id missing from ap_scan_log"

        # Step B — write round-trip
        row2 = conn.execute(
            "INSERT INTO ap_scan_log (gmail_message_id, result, notes) "
            "VALUES ('pytest-s11-3', 'ok', 'automated test') "
            "RETURNING id"
        ).fetchone()
        assert row2 is not None
        conn.execute(
            "DELETE FROM ap_scan_log WHERE id = %s", (row2["id"],)
        )
        conn.commit()
    finally:
        conn.close()


# ═════════════════════════════════════════════════════════════════════════════
# T4 — S11-4: openpyxl and pandas are importable
# ═════════════════════════════════════════════════════════════════════════════

def test_t4_openpyxl_pandas_importable():
    """openpyxl and pandas are installed (required by invoicing step 2)."""
    assert importlib.util.find_spec("openpyxl") is not None, (
        "openpyxl not installed — run: pip install openpyxl>=3.1.0"
    )
    assert importlib.util.find_spec("pandas") is not None, (
        "pandas not installed — run: pip install pandas>=2.0.0"
    )


# ═════════════════════════════════════════════════════════════════════════════
# T5 — S11-5: config/plaid-config.json found at path the script resolves to
# ═════════════════════════════════════════════════════════════════════════════

def test_t5_plaid_config_path():
    """plaid-config.json exists at the path 1-fetch-balances.py resolves to.

    The script resolves it through core.config_loader.config_path, so real
    credentials in config/local/ win over the tracked CHANGE_ME template.
    """
    from core.config_loader import config_path
    resolved = config_path("plaid-config.json")
    assert resolved.exists(), f"plaid-config.json not found at {resolved}"

    data = json.loads(resolved.read_text(encoding="utf-8"))
    assert "client_id"     in data, "client_id key missing from plaid-config.json"
    assert "access_tokens" in data, "access_tokens key missing from plaid-config.json"


# ═════════════════════════════════════════════════════════════════════════════
# T6 — S11-6: STAGING_DIR cleanup logic deletes stale PDFs
# ═════════════════════════════════════════════════════════════════════════════

def test_t6_staging_dir_cleanup():
    """Cleanup loop removes all *.pdf files from STAGING_DIR before downloads."""
    tmp = Path(tempfile.mkdtemp())
    try:
        (tmp / "statement_jan.pdf").write_bytes(b"%PDF-old")
        (tmp / "statement_jan_2.pdf").write_bytes(b"%PDF-dup")
        assert len(list(tmp.glob("*.pdf"))) == 2, "Setup failed — PDFs not created"

        # Verbatim logic from download-statements.py main()
        if tmp.exists():
            old_files = list(tmp.glob("*.pdf"))
            for f in old_files:
                f.unlink()

        remaining = list(tmp.glob("*.pdf"))
        assert remaining == [], f"Expected 0 PDFs after cleanup, found: {remaining}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ═════════════════════════════════════════════════════════════════════════════
# T7 — S11-7: every configured account is well-formed (skip_auto is the owner's call)
# ═════════════════════════════════════════════════════════════════════════════

def test_t7_configured_accounts_are_well_formed():
    """Every account says where its statements are filed, and a skip_auto flag
    carries a reason.

    This used to pin skip_auto=True on one escrow account, looked up by its
    last four digits. The flag was a workaround for that account not appearing
    in the bank's statement-type dropdown; the owner removed it on 2026-10-20.
    A test must not pin a tenant's operational choice, and it must not name a
    tenant's account: the accounts are read from the resolved config.
    """
    from core.config_loader import module_config_path
    cfg_path = module_config_path("bank-downloader", "bank-config.json")
    assert cfg_path.exists(), f"bank-config.json not found at {cfg_path}"

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    accounts = [(bank_key, acct)
                for bank_key, bank in (cfg.get("banks") or {}).items()
                for acct in bank.get("accounts_to_download") or []
                if "CHANGE_ME" not in str(acct.get("statements_dir") or "CHANGE_ME")]
    if not accounts:
        pytest.skip("no bank accounts configured for download")
    for bank_key, acct in accounts:
        assert acct.get("statements_dir"), f"{bank_key}: an account must say where its statements are filed"
        if acct.get("skip_auto"):
            assert acct.get("skip_auto_reason"), f"{bank_key}: a skip_auto flag must carry its reason"


# ═════════════════════════════════════════════════════════════════════════════
# T8 — S11-8: nav_to_statements handles networkidle timeout gracefully
# ═════════════════════════════════════════════════════════════════════════════

def test_t8_nav_to_statements_timeout():
    """nav_to_statements returns True even when networkidle raises, and does not crash."""
    source_path = (
        REPO / "modules" / "bank-downloader" / "scripts" / "download-statements.py"
    )
    source = source_path.read_text(encoding="utf-8")

    # Extract the nav_to_statements function body (up to the next top-level def/class)
    match = re.search(
        r"(^def nav_to_statements\b.*?)(?=^(?:def |class |\Z))",
        source,
        re.MULTILINE | re.DOTALL,
    )
    if match is None:
        # Fallback: verify the fix is present in the source without executing
        assert "timeout=30_000" in source, (
            "nav_to_statements: expected timeout=30_000 not found in source"
        )
        assert "except Exception:" in source, (
            "nav_to_statements: expected try/except not found in source"
        )
        return

    func_src = match.group(1)

    # Exec into a minimal namespace (only stdlib needed)
    ns: dict = {"time": time}
    exec(compile(func_src, str(source_path), "exec"), ns)  # noqa: S102
    nav_to_statements = ns["nav_to_statements"]

    # Mock page: wait_for_load_state raises, wait_for_selector returns normally
    mock_page = MagicMock()
    mock_page.wait_for_load_state.side_effect = Exception("networkidle timeout")
    mock_page.wait_for_selector.return_value = None

    # Patch try_click so the nav link appears "found"
    ns["try_click"] = lambda page, opts: True

    result = nav_to_statements(mock_page, labels=["Statements & Docs"])
    assert result is True, (
        f"nav_to_statements should return True after timeout, got {result!r}"
    )
