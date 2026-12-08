"""P0 — Step 2 must survive one bad row.

Production run #1895 (2026-10-13): the first `fetched` row's PDF had been
trashed out of `_Review`, `store.download_to_temp` raised `FileNotFoundError`,
and because the per-row body had no `try`, the exception left `parse_invoices`
BEFORE the single `save_db` commit — so every update made earlier in that run
was rolled back with it. Cloud Run retried the task (#1896) and it died
identically.

This pins the isolation: a bad row becomes `status='error'` (message contains
"not found", which is what Retry's ap.py:214-219 branch keys on) and the NEXT
row is still parsed and the commit still runs.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"


@pytest.fixture(scope="module")
def step2():
    """Import the module by path (its own bootstrap needs scripts/ on sys.path)."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "step2_parse_under_test", SCRIPTS / "step2_parse.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(SCRIPTS))


class _Cursor:
    def __init__(self, rows=None):
        self._rows = rows or []

    def fetchall(self):
        return self._rows


class _Conn:
    """Records every UPDATE so the test can assert per-row outcomes."""

    def __init__(self, rows):
        self.rows = rows
        self.updates = []
        self.closed = False

    def execute(self, sql, params=None):
        if "FROM invoices" in sql and "WHERE status" in sql:
            return _Cursor(self.rows)
        if "UPDATE invoices" in sql:
            self.updates.append((sql, params))
        return _Cursor()

    def commit(self):
        pass

    def close(self):
        self.closed = True

    def by_invoice(self):
        return {p[-1]: (sql, p) for sql, p in self.updates}


class _Store:
    def __init__(self, fail_paths):
        self.fail_paths = set(fail_paths)
        self.downloaded = []

    def download_to_temp(self, path):
        if path in self.fail_paths:
            raise FileNotFoundError(f"File not found in Drive: {path}")
        self.downloaded.append(path)
        # Under tempfile.gettempdir() so cleanup_tempfile() will try to unlink
        # it and silently swallow the OSError.
        return Path("/tmp") / Path(path).name


def _wire(step2, monkeypatch, conn, store, committed):
    monkeypatch.setattr(step2, "init_db", lambda config=None: True)
    monkeypatch.setattr(step2, "open_db", lambda config=None: (conn, None, None))
    monkeypatch.setattr(
        step2, "save_db",
        lambda c, d=None, t=None: committed.__setitem__("n", committed["n"] + 1))
    monkeypatch.setattr(step2, "get_or_default_store", lambda s=None: store)
    monkeypatch.setattr(step2, "extract_pdf_text",
                        lambda p, max_pages=10: "INVOICE TEXT")
    monkeypatch.setattr(step2, "call_llm", lambda config, text: {
        "vendor_name": "Good Vendor", "amount_due": 10.0, "currency": "USD",
        "due_date": "2026-01-01", "invoice_date": "2026-01-01",
        "billed_to_llc": None, "invoice_number": "X1", "description": "d",
    })


def test_one_missing_pdf_does_not_abort_the_step(step2, monkeypatch):
    """The #1895 shape: row 1's PDF is gone, row 2 is fine."""
    rows = [
        {"id": 1895, "inbox_path": "Invoices/Inbox/_Review/missing.pdf"},
        {"id": 1896, "inbox_path": "Invoices/Inbox/Good Vendor/good.pdf"},
    ]
    conn = _Conn(rows)
    store = _Store({rows[0]["inbox_path"]})
    committed = {"n": 0}
    _wire(step2, monkeypatch, conn, store, committed)

    n = step2.parse_invoices({"llcs": []})

    assert n == 1, "only the good row counts as parsed"
    assert committed["n"] == 1, (
        "save_db must still run — otherwise the good row's UPDATE is lost, "
        "which is exactly what #1895 did"
    )

    outcomes = conn.by_invoice()
    assert 1895 in outcomes, "the bad row must be recorded as an error"
    err_sql, err_params = outcomes[1895]
    assert "status='error'" in err_sql
    assert "not found" in (err_params[0] or "").lower(), (
        "Retry's ap.py:214-219 branch keys on 'not found' to treat the row as "
        "a missing PDF — the message must carry it"
    )

    assert 1896 in outcomes, "the row after the bad one must still be parsed"
    ok_sql, _ = outcomes[1896]
    assert "pending_approval" in ok_sql


def test_dry_run_records_no_error_update(step2, monkeypatch):
    """A dry run must not write an error row for a missing PDF."""
    rows = [{"id": 7, "inbox_path": "Invoices/Inbox/_Review/gone.pdf"}]
    conn = _Conn(rows)
    store = _Store({rows[0]["inbox_path"]})
    committed = {"n": 0}
    _wire(step2, monkeypatch, conn, store, committed)

    step2.parse_invoices({"llcs": []}, dry_run=True)

    assert conn.updates == [], "dry_run must not write status='error'"
    assert committed["n"] == 0
