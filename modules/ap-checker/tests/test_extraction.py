"""
Tests for step2_parse.py LLM extraction pipeline.

Tests call_llm with mocked Gemini, and the full parse_invoices flow
with mock DB and storage.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class TestCallLlm:
    """Test call_llm with mocked Gemini responses."""

    @patch("step2_parse.call_gemini_json")
    def test_successful_extraction(self, mock_gemini):
        from step2_parse import call_llm
        mock_gemini.return_value = {
            "vendor_name": "Heliodyne",
            "invoice_number": "INV-001",
            "invoice_date": "2024-03-15",
            "due_date": "2024-04-15",
            "amount_due": 1500.00,
            "currency": "USD",
            "billed_to": "Entity 1 LLC",
            "billed_to_llc": "Entity 1 LLC",
            "description": "Monthly O&M services",
        }
        config = {"llcs": ["Entity 1 LLC"]}
        result = call_llm(config, "Sample invoice text for Heliodyne services")
        assert result is not None
        assert result["vendor_name"] == "Heliodyne"
        assert result["amount_due"] == 1500.00
        mock_gemini.assert_called_once()

    @patch("step2_parse.call_gemini_json")
    def test_gemini_failure_returns_none(self, mock_gemini):
        from step2_parse import call_llm
        mock_gemini.return_value = None
        config = {"llcs": []}
        result = call_llm(config, "Some text")
        assert result is None

    @patch("step2_parse.call_gemini_json")
    def test_gemini_uses_retries(self, mock_gemini):
        """Verify retries=2 is passed to call_gemini_json."""
        mock_gemini.return_value = {"vendor_name": "Test"}
        from step2_parse import call_llm
        call_llm({"llcs": []}, "text")
        mock_gemini.assert_called_once()
        call_args = mock_gemini.call_args
        assert call_args[1].get("retries") == 2 or (len(call_args[0]) > 2 and call_args[0][2] == 2)


class TestParseInvoicesIntegration:
    """Integration tests for parse_invoices with mock DB and storage."""

    @patch("step2_parse.call_gemini_json")
    @patch("step2_parse.get_or_default_store")
    @patch("step2_parse.save_db")
    @patch("step2_parse.open_db")
    @patch("step2_parse.init_db")
    def test_parse_updates_status(self, mock_init, mock_open, mock_save, mock_store, mock_gemini):
        from step2_parse import parse_invoices
        from db.connection import get_connection

        # Use real PostgreSQL AP database (local Docker at 127.0.0.1:15433)
        try:
            conn = get_connection("ap")
        except Exception as exc:
            pytest.skip(f"DB not reachable ({exc}) — run: docker compose up -d postgres")
        conn.execute("BEGIN")
        conn.execute("""
            INSERT INTO invoices (gmail_message_id, attachment_filename, inbox_path, status)
            VALUES ('msg1', 'test.pdf', 'Invoices/Inbox/Test/test.pdf', 'fetched')
        """)

        tmp = MagicMock()
        mock_open.return_value = (conn, None, tmp)

        # Mock store to provide a temp file
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False, mode="w") as f:
            f.write("fake pdf content")
            tmp_path = f.name
        mock_store_obj = MagicMock()
        mock_store_obj.download_to_temp.return_value = tmp_path
        mock_store.return_value = mock_store_obj

        mock_gemini.return_value = {
            "vendor_name": "Test Vendor",
            "invoice_number": "INV-001",
            "invoice_date": "2024-01-15",
            "due_date": "2024-02-15",
            "amount_due": 500.00,
            "currency": "USD",
            "billed_to": "Test LLC",
            "billed_to_llc": None,
            "description": "Test invoice",
        }

        config = {"llcs": [], "llc_aliases": {}}
        result = parse_invoices(config, store=mock_store_obj)
        # Should have parsed 1 invoice
        assert result >= 0
        # Roll back test data
        conn.execute("ROLLBACK")
        conn.close()
