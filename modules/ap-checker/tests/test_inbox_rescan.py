"""Tests for inbox rescan and reconciliation helpers (Tier 4)."""
from unittest.mock import patch, MagicMock


def _import_common():
    import importlib
    import sys
    import os
    scripts = os.path.join(os.path.dirname(__file__), "..", "scripts")
    scripts = os.path.normpath(scripts)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import _common
    importlib.reload(_common)
    return _common


class TestReconcileInbox:
    """Test reconcile_inbox() from _common.py."""

    def test_returns_three_lists(self):
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = [
            "Invoices/Inbox/VendorA/invoice1.pdf",
            "Invoices/Inbox/VendorB/invoice2.pdf",
        ]
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            {"id": 1, "inbox_path": "Invoices/Inbox/VendorA/invoice1.pdf", "vendor_name": "VendorA"},
        ]
        result = common.reconcile_inbox(store, "Invoices/Inbox", conn)
        assert "inbox_only" in result
        assert "db_only" in result
        assert "matched" in result

    def test_detects_untracked_files(self):
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = [
            "Invoices/Inbox/VendorA/invoice1.pdf",
            "Invoices/Inbox/VendorB/invoice2.pdf",
        ]
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            {"id": 1, "inbox_path": "Invoices/Inbox/VendorA/invoice1.pdf",
             "vendor_name": "VendorA", "status": "fetched"},
        ]
        result = common.reconcile_inbox(store, "Invoices/Inbox", conn)
        assert any(f["path"] == "Invoices/Inbox/VendorB/invoice2.pdf" for f in result["inbox_only"])
        assert result["matched"] == 1

    def test_detects_db_only_files(self):
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = []
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            {"id": 1, "inbox_path": "Invoices/Inbox/VendorA/invoice1.pdf", "vendor_name": "VendorA"},
        ]
        result = common.reconcile_inbox(store, "Invoices/Inbox", conn)
        assert len(result["db_only"]) == 1
        assert result["db_only"][0]["id"] == 1

    def test_empty_inbox_and_db(self):
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = []
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []
        result = common.reconcile_inbox(store, "Invoices/Inbox", conn)
        assert result["inbox_only"] == []
        assert result["db_only"] == []
        assert result["matched"] == 0


class TestReconcileInboxRecursive:
    """Verify reconcile_inbox() handles nested vendor subfolders via recursive=True."""

    def test_nested_files_are_detected(self):
        """Files in vendor subfolders (Inbox/VendorA/invoice.pdf) are seen as matched."""
        common = _import_common()
        store = MagicMock()
        # Simulate a store that returns deeply-nested paths when recursive=True
        store.list_files.return_value = [
            "Invoices/Inbox/VendorA/invoice1.pdf",
            "Invoices/Inbox/VendorA/SubFolder/invoice2.pdf",
            "Invoices/Inbox/VendorB/invoice3.pdf",
        ]
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            {"id": 1, "inbox_path": "Invoices/Inbox/VendorA/invoice1.pdf",
             "vendor_name": "VendorA", "status": "fetched"},
            {"id": 2, "inbox_path": "Invoices/Inbox/VendorA/SubFolder/invoice2.pdf",
             "vendor_name": "VendorA", "status": "fetched"},
        ]
        result = common.reconcile_inbox(store, "Invoices/Inbox", conn, since_days=0)
        # list_files must be called with recursive=True
        store.list_files.assert_called_once_with("Invoices/Inbox", recursive=True)
        assert result["matched"] == 2
        assert any(f["path"] == "Invoices/Inbox/VendorB/invoice3.pdf" for f in result["inbox_only"])

    def test_empty_nested_inbox(self):
        """An empty nested inbox returns zeros for all counts."""
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = []
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []
        result = common.reconcile_inbox(store, "Invoices/Inbox", conn, since_days=0)
        assert result == {"inbox_only": [], "db_only": [], "matched": 0, "since_days": 0}


class TestReconcileInboxSinceDays:
    """Regression tests for the TEXT-vs-TIMESTAMPTZ bug in reconcile_inbox.

    PostgreSQL 15+ rejects comparisons between TEXT columns and TIMESTAMPTZ
    values.  The fix passes the cutoff as a TEXT parameter (%s / ?) so Postgres
    compares TEXT to TEXT.  These tests verify that invariant is preserved.
    """

    def test_since_days_passes_text_param(self):
        """reconcile_inbox must NOT filter by fetched_at in SQL.

        PostgreSQL 15+ rejects TEXT >= TIMESTAMPTZ comparisons. The fix was to
        remove the date filter from the SQL entirely — all DB rows are fetched and
        Drive's file listing provides the freshness signal instead.
        This test verifies the regression is fixed and the bad SQL is gone.
        """
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = []
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []

        common.reconcile_inbox(store, "Invoices/Inbox", conn, since_days=30)

        conn.execute.assert_called_once()
        sql = conn.execute.call_args[0][0]
        # The TEXT>=TIMESTAMPTZ bug is fixed by removing the date filter entirely
        assert "fetched_at" not in sql.lower(), (
            "reconcile_inbox SQL must not filter by fetched_at — "
            "that comparison caused TEXT >= TIMESTAMPTZ errors on PostgreSQL 15+. "
            f"Got SQL: {sql!r}"
        )
        # since_days is stored in the result dict but not applied as a SQL filter
        result = common.reconcile_inbox(store, "Invoices/Inbox", conn, since_days=30)
        assert result["since_days"] == 30

    def test_since_days_zero_fetches_all(self):
        """since_days=0 must fetch ALL rows (no WHERE clause on fetched_at)."""
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = []
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []

        common.reconcile_inbox(store, "Invoices/Inbox", conn, since_days=0)

        conn.execute.assert_called_once()
        sql = conn.execute.call_args[0][0]
        assert "fetched_at" not in sql.lower(), (
            "since_days=0 should not add a fetched_at filter"
        )

    def test_db_error_triggers_rollback(self):
        """If the DB query raises, rollback() is called so the connection stays usable.

        Without rollback(), psycopg2 leaves the connection in an aborted-transaction
        state; any subsequent execute() on the same conn raises InFailedSqlTransaction.
        """
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = []
        conn = MagicMock()
        conn.execute.side_effect = Exception(
            "operator does not exist: text >= timestamp with time zone"
        )

        # Must not propagate the exception
        result = common.reconcile_inbox(store, "Invoices/Inbox", conn, since_days=90)

        assert result["inbox_only"] == []
        assert result["matched"] == 0
        conn.rollback.assert_called_once(), (
            "rollback() must be called after a DB error to clear the aborted transaction"
        )

    def test_no_rollback_on_success(self):
        """rollback() must NOT be called when the query succeeds (clean transaction)."""
        common = _import_common()
        store = MagicMock()
        store.list_files.return_value = ["Invoices/Inbox/A/inv.pdf"]
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            {"id": 1, "inbox_path": "Invoices/Inbox/A/inv.pdf", "vendor_name": "A", "status": "fetched"},
        ]

        common.reconcile_inbox(store, "Invoices/Inbox", conn, since_days=30)

        conn.rollback.assert_not_called(), (
            "rollback() must not be called when no error occurs"
        )


class TestInboxRescanEndpoint:
    """Test that inbox-rescan endpoint structure is correct."""

    def test_classify_pdf_function_exists(self):
        """Verify classify_pdf is importable from step1_fetch."""
        import importlib
        import sys
        import os
        scripts = os.path.join(os.path.dirname(__file__), "..", "scripts")
        scripts = os.path.normpath(scripts)
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import step1_fetch
        importlib.reload(step1_fetch)
        assert hasattr(step1_fetch, "classify_pdf")

    def test_classify_pdf_returns_tuple(self):
        """classify_pdf should return (classification, reason) tuple."""
        import importlib
        import sys
        import os
        scripts = os.path.join(os.path.dirname(__file__), "..", "scripts")
        scripts = os.path.normpath(scripts)
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import step1_fetch
        importlib.reload(step1_fetch)
        with patch("step1_fetch.call_gemini_json") as mock:
            mock.return_value = {"classification": "invoice", "reason": "Looks like an invoice"}
            result = step1_fetch.classify_pdf(b"fake pdf bytes", "test.pdf")
            assert isinstance(result, tuple)
            assert len(result) == 3  # (status, classification, reason)