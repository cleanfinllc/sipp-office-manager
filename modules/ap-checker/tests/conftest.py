"""
Shared pytest fixtures for AP Checker tests.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Ensure scripts/ is importable
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Point at local Docker Postgres (127.0.0.1:15433) so no Cloud SQL proxy is needed
os.environ.setdefault("DB_HOST",     "127.0.0.1")
os.environ.setdefault("DB_PORT",     "15433")
os.environ.setdefault("DB_USER",     "sipp_app")
os.environ.setdefault("DB_PASSWORD", "sipp_local")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


# ── Config fixtures ───────────────────────────────────────────────────────────

@pytest.fixture
def ap_config():
    """Minimal AP config for testing."""
    return {
        "llcs": [
            "Entity 1 LLC",
            "Entity 2 LLC",
            "Entity 3 LLC",
            "Entity 4 LLC",
            "Entity 5 LLC",
            "Entity 6 LLC",
            "Entity 7 LLC",
            "Entity 8 LLC",
        ],
        "llc_aliases": {
            "Entity1": "Entity 1 LLC",
            "Entity2": "Entity 2 LLC",
            "Entity3": "Entity 3 LLC",
            "Lakeside": "Entity 4 LLC",
            "Entity5": "Entity 5 LLC",
            "Bayport": "Entity 6 LLC",
            "Crestline": "Entity 7 LLC",
            "PR 1": "Entity 8 LLC",
        },
        "gmail": {
            "source_label": "AP-Invoices",
            "completed_label": "AP-Invoices/Done",
            "max_emails_per_run": 50,
        },
        "paths": {
            "inbox_folder": "Invoices/Inbox",
            "invoices_root": "Invoices",
            "review_folder": "_Review",
        },
    }


@pytest.fixture
def vendor_map():
    """Sample vendor map for routing tests."""
    return {
        "heliodyne": "OM - Heliodyne",
        "sunrun": "OM - Sunrun",
        "solarcity": "OM - SolarCity",
        "tesla": "OM - Tesla",
        "recurrent": "Legal - Recurrent Energy",
    }


@pytest.fixture
def mock_db_conn():
    """Real PostgreSQL AP database connection, rolled back after each test."""
    if not os.environ.get("DB_HOST"):
        pytest.skip(
            "DB_HOST not set — start Cloud SQL proxy: "
            "python scripts/cloud-sql-proxy.py start"
        )
    sys.path.insert(0, str(REPO_ROOT))
    from db.connection import get_connection
    conn = get_connection("ap")
    conn.execute("BEGIN")
    yield conn
    conn.execute("ROLLBACK")
    conn.close()


@pytest.fixture
def sample_invoice_row(mock_db_conn):
    """Insert a sample invoice and return the row dict."""
    mock_db_conn.execute("""
        INSERT INTO invoices (gmail_message_id, attachment_filename, email_sender,
                              email_subject, inbox_path, vendor_name, amount_due, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, ("msg123", "invoice.pdf", "billing@heliodyne.com",
          "Invoice #INV-2024-001", "Invoices/Inbox/Heliodyne/invoice.pdf",
          "Heliodyne", 1500.00, "approved"))
    return mock_db_conn.execute("SELECT * FROM invoices WHERE id = 1").fetchone()


@pytest.fixture
def mock_store():
    """Mock storage provider."""
    store = MagicMock()
    store.exists.return_value = True
    store.makedirs.return_value = None
    store.move.return_value = "Invoices/OM - Heliodyne/invoice.pdf"
    store.list_folders.return_value = [
        {"name": "OM - Heliodyne"},
        {"name": "OM - Sunrun"},
        {"name": "Legal - Recurrent Energy"},
        {"name": "Inbox"},
    ]
    return store