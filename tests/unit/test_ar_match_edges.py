"""AR reconciliation edges (WS9 items 1-2).

Item 2 is about REPORTED AR, so the fixtures are what the matcher actually
sees: the real ``3-match-ar.py`` runs against a throwaway sqlite database with
the production table shapes (the agent SQL targets the sqlite-compatible
dialect, see ``db/connection.py``). Nothing here touches Postgres.
"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ar-checker" / "scripts"

DDL = """
CREATE TABLE ppa_invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_co TEXT NOT NULL,
    customer TEXT NOT NULL DEFAULT 'Customer', invoice_month INTEGER NOT NULL,
    invoice_year INTEGER NOT NULL, total_amount DOUBLE PRECISION,
    pdf_path TEXT NOT NULL DEFAULT '', scanned_at TEXT NOT NULL DEFAULT 'x');
CREATE TABLE bank_deposits (
    id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT NOT NULL,
    bank TEXT NOT NULL DEFAULT 'b', account_number TEXT NOT NULL DEFAULT '1',
    txn_date TEXT, txn_month INTEGER, txn_year INTEGER, description TEXT,
    amount DOUBLE PRECISION NOT NULL, statement_month INTEGER NOT NULL DEFAULT 1,
    statement_year INTEGER NOT NULL DEFAULT 2026, pdf_path TEXT NOT NULL,
    scanned_at TEXT NOT NULL DEFAULT 'x', is_noise INTEGER DEFAULT 0,
    noise_reason TEXT);
CREATE TABLE ar_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, invoice_id INTEGER NOT NULL,
    deposit_id INTEGER, match_status TEXT NOT NULL, match_type TEXT,
    match_confidence DOUBLE PRECISION, amount_delta DOUBLE PRECISION,
    days_to_payment INTEGER, notes TEXT, matched_at TEXT NOT NULL);
CREATE UNIQUE INDEX ix_ar_matches_invoice ON ar_matches(invoice_id);
CREATE TABLE deposit_invoice_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT, deposit_id INTEGER NOT NULL,
    invoice_id INTEGER NOT NULL, allocation_amount DOUBLE PRECISION,
    match_type TEXT, linked_at TEXT, UNIQUE(deposit_id, invoice_id));
"""

CFG = {"scan_years": [2026],
       "match_settings": {"amount_tolerance_pct": 1.0, "payment_window_months": 3}}
ARGS = SimpleNamespace(year=None, llc=None, rematch=False)
LLC = "Alpha Solar LLC"


@pytest.fixture(scope="module")
def match():
    spec = importlib.util.spec_from_file_location("match_ar_under_test", SCRIPTS / "3-match-ar.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(DDL)
    yield conn
    conn.close()


def add_invoice(conn, month, amount, llc=LLC):
    cur = conn.execute(
        "INSERT INTO ppa_invoices (project_co, invoice_month, invoice_year, total_amount, pdf_path)"
        " VALUES (?, ?, 2026, ?, ?)", (llc, month, amount, f"inv-{llc}-{month}-{amount}.pdf"))
    return cur.lastrowid


def add_deposit(conn, date_s, amount, pdf_path="qbo://realm/1", llc=LLC):
    y, m = int(date_s[:4]), int(date_s[5:7])
    cur = conn.execute(
        "INSERT INTO bank_deposits (entity, txn_date, txn_month, txn_year, amount, pdf_path,"
        " description) VALUES (?, ?, ?, ?, ?, ?, 'ACH CREDIT')",
        (llc, date_s, m, y, amount, pdf_path))
    return cur.lastrowid


def status_of(conn, inv_id):
    r = conn.execute("SELECT match_status FROM ar_matches WHERE invoice_id=?", (inv_id,)).fetchone()
    return r["match_status"] if r else None


def links(conn):
    return [(r["deposit_id"], r["invoice_id"]) for r in
            conn.execute("SELECT deposit_id, invoice_id FROM deposit_invoice_links ORDER BY id")]


class TestPartialIsAGuessNotAPayment:
    def test_two_run_september_payment_is_not_stolen_by_august(self, match, db):
        """The plan's fixture. August is unpaid; September's exact payment sits
        5% off August's amount, so run 1 can only call it a partial for August.
        Run 2 sees September's invoice: it must match that deposit exactly and
        August must go back to unmatched. Before the fix run 1 LINKED the
        deposit to August, so September stayed unmatched forever."""
        aug = add_invoice(db, 8, 10000.00)
        dep = add_deposit(db, "2026-10-05", 9500.00)
        db.commit()

        match.match_invoices(CFG, db, ARGS)
        assert status_of(db, aug) == "partial"
        assert links(db) == [], "a partial must not write deposit_invoice_links"

        sep = add_invoice(db, 9, 9500.00)
        db.commit()
        match.match_invoices(CFG, db, ARGS)

        assert status_of(db, sep) == "matched"
        assert status_of(db, aug) == "unmatched", "August was re-evaluated and lost the deposit"
        assert links(db) == [(dep, sep)]

    def test_partial_is_reevaluated_every_run(self, match, db):
        aug = add_invoice(db, 8, 10000.00)
        add_deposit(db, "2026-09-10", 9500.00)
        db.commit()
        match.match_invoices(CFG, db, ARGS)
        assert status_of(db, aug) == "partial"
        # the exact payment arrives later
        exact = add_deposit(db, "2026-10-01", 10000.00, pdf_path="qbo://realm/2")
        db.commit()
        match.match_invoices(CFG, db, ARGS)
        assert status_of(db, aug) == "matched"
        assert links(db) == [(exact, aug)]

    def test_legacy_partial_link_is_released(self, match, db):
        """A partial written by an older run holds a link that hides its deposit."""
        aug = add_invoice(db, 8, 10000.00)
        dep = add_deposit(db, "2026-10-05", 9500.00)
        db.execute("INSERT INTO ar_matches (invoice_id, deposit_id, match_status, matched_at)"
                   " VALUES (?, ?, 'partial', 'x')", (aug, dep))
        db.execute("INSERT INTO deposit_invoice_links (deposit_id, invoice_id, allocation_amount)"
                   " VALUES (?, ?, 10000)", (dep, aug))
        sep = add_invoice(db, 9, 9500.00)
        db.commit()
        match.match_invoices(CFG, db, ARGS)
        assert status_of(db, sep) == "matched"
        assert (dep, aug) not in links(db)


class TestDedupOnlyAcrossSources:
    def test_two_genuine_same_day_same_amount_qbo_deposits_both_survive(self, match, db):
        """Two real payments of the same amount on one day, both from QBO, are
        two payments. The old GROUP BY flagged the second as a duplicate."""
        add_invoice(db, 8, 4000.00)
        add_invoice(db, 9, 4000.00)
        a = add_deposit(db, "2026-10-05", 4000.00, pdf_path="qbo://realm/11")
        b = add_deposit(db, "2026-10-05", 4000.00, pdf_path="qbo://realm/12")
        db.commit()
        match.match_invoices(CFG, db, ARGS)
        flags = {r["id"]: r["is_noise"] for r in db.execute("SELECT id, is_noise FROM bank_deposits")}
        assert flags == {a: 0, b: 0}
        assert all(status_of(db, i) == "matched" for i in (1, 2))

    def test_same_deposit_from_qbo_and_statement_pdf_is_one_deposit(self, match, db):
        q = add_deposit(db, "2026-10-05", 4000.00, pdf_path="qbo://realm/11")
        pdf = add_deposit(db, "2026-10-05", 4000.00, pdf_path="statements/2026-10.pdf")
        db.commit()
        match._phase0_noise_and_dedup(db, None)
        flags = {r["id"]: r["is_noise"] for r in db.execute("SELECT id, is_noise FROM bank_deposits")}
        assert flags == {q: 0, pdf: 1}

    def test_a_third_same_day_payment_is_not_swallowed(self, match, db):
        """QBO saw two payments, the statement PDF three: only two can be copies."""
        for n in (1, 2):
            add_deposit(db, "2026-10-05", 4000.00, pdf_path=f"qbo://realm/{n}")
        pdfs = [add_deposit(db, "2026-10-05", 4000.00, pdf_path="statements/2026-10.pdf")
                for _ in range(3)]
        db.commit()
        match._phase0_noise_and_dedup(db, None)
        noisy = [r["id"] for r in db.execute("SELECT id FROM bank_deposits WHERE is_noise=1")]
        assert sorted(noisy) == sorted(pdfs[:2])


class TestNonPositiveInvoiceNeverMatches:
    def test_score_amount_rejects_negative_total(self, match):
        assert match.score_amount(-500.00, 12000.00, 1.0) == (0.0, "unmatched")
        assert match.score_amount(0, 100.0, 1.0) == (0.0, "unmatched")
        assert match.score_amount(None, 100.0, 1.0) == (0.0, "unmatched")

    def test_credit_memo_does_not_swallow_a_deposit(self, match, db):
        credit = add_invoice(db, 8, -500.00)
        real = add_invoice(db, 9, 12000.00)
        dep = add_deposit(db, "2026-10-05", 12000.00)
        db.commit()
        match.match_invoices(CFG, db, ARGS)
        assert status_of(db, credit) == "unmatched"
        assert status_of(db, real) == "matched"
        assert links(db) == [(dep, real)]


class TestOpenArIncludesPartialShortfall:
    @pytest.fixture(scope="class")
    def runner(self):
        spec = importlib.util.spec_from_file_location("run_ar_check_under_test",
                                                       SCRIPTS / "run-ar-check.py")
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(SCRIPTS))
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path.remove(str(SCRIPTS))
        return mod

    def test_email_open_ar_has_the_shortfall_and_collected_has_no_partial(self, runner, db):
        aug = add_invoice(db, 8, 10000.00)
        dep = add_deposit(db, "2026-09-10", 9500.00)
        paid = add_invoice(db, 7, 3000.00)
        paid_dep = add_deposit(db, "2026-08-10", 3000.00, pdf_path="qbo://realm/9")
        for inv, d, st in ((aug, dep, "partial"), (paid, paid_dep, "matched")):
            db.execute("INSERT INTO ar_matches (invoice_id, deposit_id, match_status, matched_at)"
                       " VALUES (?, ?, ?, 'x')", (inv, d, st))
        db.execute("INSERT INTO deposit_invoice_links (deposit_id, invoice_id, allocation_amount)"
                   " VALUES (?, ?, 3000)", (paid_dep, paid))
        db.commit()
        row = runner.fetch_llc_summary(db, {2026}, "", [])[0]
        assert row["open_ar"] == 500.00          # the 5% shortfall, not 0
        assert row["collected"] == 3000.00       # the partial is not collected
        assert row["partial"] == 1 and row["matched"] == 1

    def test_report_summary_open_ar(self):
        spec = importlib.util.spec_from_file_location("report_under_test", SCRIPTS / "4-report.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rows = [
            {"match_status": "partial", "invoice_amount": 10000.0, "payment_amount": 9500.0},
            {"match_status": "partial", "invoice_amount": 8000.0, "payment_amount": 8300.0},
            {"match_status": "unmatched", "invoice_amount": 700.0, "payment_amount": None},
        ]
        assert [mod.partial_shortfall(r) for r in rows[:2]] == [500.0, 0.0]
