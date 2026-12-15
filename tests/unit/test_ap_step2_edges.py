"""AP step 2 — vendor validation, duplicate check, extraction normalisers
(WS8 items 4, 5, 9). Fixtures are the shapes production produced, not whatever
the parser happens to accept."""
from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AP = ROOT / "modules" / "ap-checker" / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(AP))

import _common  # noqa: E402


@pytest.fixture(scope="module")
def step2():
    spec = importlib.util.spec_from_file_location("ap_step2_edges", AP / "step2_parse.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ap_step2_edges"] = mod
    spec.loader.exec_module(mod)
    return mod


# ── item 5: validate_vendor_name ─────────────────────────────────────────────

@pytest.mark.parametrize("name", [
    "1234 Mission St",
    "1234 Mission Street, Suite 200",
    "500 W Main St. Ste 4",
    "9 Oak Avenue, San Jose",
    "PO Box 4402",
    "P.O. Box 77",
    "San Jose, CA 95112",
    "billing@acme-solar.example",
    "www.acme-solar.example",
    "12345",
    "null", "N/A", "Unknown", "Unknown_2026-11-09", "  ", None, "X",
])
def test_non_company_vendor_names_are_rejected(name):
    assert _common.validate_vendor_name(name) is None


@pytest.mark.parametrize("name", [
    "Acme Pest", "Fine Finish", "Sunward Solar", "3M", "1st Choice Plumbing",
    "100 Pine Street Plumbing", "7-Eleven", "Sam Rivera", "Pine Hollow Mowing - Pat Morgan",
])
def test_real_names_survive(name):
    assert _common.validate_vendor_name(name) == name


# ── item 4: find_duplicate ───────────────────────────────────────────────────

class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class DupConn:
    """Answers find_duplicate's SELECT from a list of existing rows, applying
    the SQL's own predicates (status set, id, normalised invoice number)."""

    def __init__(self, existing=(), parse_rows=()):
        self.existing = list(existing)
        self.parse_rows = list(parse_rows)
        self.updates = []
        self.queries = []

    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        self.queries.append(flat)
        if "regexp_replace" in flat:
            accepted = set(_common.ACCEPTED_STATUSES)
            exclude, key = params
            return _Cur([r for r in self.existing
                         if r["status"] in accepted and r["id"] != exclude
                         and _common.invoice_number_key(r["invoice_number"]) == key])
        if flat.startswith("SELECT * FROM invoices"):
            return _Cur(self.parse_rows)
        if flat.startswith("UPDATE invoices"):
            self.updates.append((flat, params))
        return _Cur([])

    def commit(self):
        pass

    def close(self):
        pass


SUNWARD = {"id": 40, "vendor_name": "Sunward Solar", "invoice_number": "SW-8812",
            "amount_due": 18250.0, "status": "filed", "gmail_message_id": "g1"}
PEST_BILL = {"id": 41, "vendor_name": "Acme Pest", "invoice_number": "2500417",
       "amount_due": 640.0, "status": "pending_approval", "gmail_message_id": "g2"}


def test_same_vendor_number_amount_is_a_duplicate_across_formatting():
    c = DupConn([PEST_BILL])
    hit = _common.find_duplicate(c, "Acme Pest, Inc.", "INV-2500417", 640.0, exclude_id=99)
    assert hit and hit["id"] == 41


def test_a_filed_original_is_still_the_original():
    c = DupConn([SUNWARD])
    assert _common.find_duplicate(c, "Sunward Solar LLC", "sw 8812", 18250.0, exclude_id=99)["id"] == 40


def test_different_amount_is_a_revision_not_a_duplicate():
    assert _common.find_duplicate(DupConn([PEST_BILL]), "Acme Pest", "2500417", 700.0, exclude_id=99) is None


def test_same_number_from_another_vendor_is_not_a_duplicate():
    assert _common.find_duplicate(DupConn([PEST_BILL]), "Fine Finish", "2500417", 640.0, exclude_id=99) is None


def test_row_never_matches_itself_and_error_rows_are_not_originals():
    err = dict(PEST_BILL, id=99, status="error")
    assert _common.find_duplicate(DupConn([err]), "Acme Pest", "2500417", 640.0, exclude_id=7) is None
    assert _common.find_duplicate(DupConn([PEST_BILL]), "Acme Pest", "2500417", 640.0, exclude_id=41) is None


def test_recurring_bill_with_an_account_number_is_not_a_duplicate():
    """A monthly fixed-amount bill whose "invoice number" is really the account
    number: vendor, number and amount agree every month, the DATE does not."""
    oct_bill = dict(PEST_BILL, invoice_date="2026-10-01")
    c = DupConn([oct_bill])
    assert _common.find_duplicate(c, "Acme Pest", "2500417", 640.0, exclude_id=99,
                                  invoice_date="2026-11-01") is None
    # same date, in whatever dressing -> still the same bill
    for same in ("2026-10-01", "10/01/2026", date(2026, 10, 1), "2026-10-01T00:00:00"):
        assert _common.find_duplicate(c, "Acme Pest", "2500417", 640.0, exclude_id=99,
                                      invoice_date=same)["id"] == 41


def test_an_unknown_date_on_either_side_rules_nothing_out():
    dated = DupConn([dict(PEST_BILL, invoice_date="2026-10-01")])
    undated = DupConn([dict(PEST_BILL, invoice_date=None)])
    for unknown in (None, "", "see attached"):
        assert _common.find_duplicate(dated, "Acme Pest", "2500417", 640.0,
                                      exclude_id=99, invoice_date=unknown)["id"] == 41
    assert _common.find_duplicate(undated, "Acme Pest", "2500417", 640.0,
                                  exclude_id=99, invoice_date="2026-11-01")["id"] == 41


def test_missing_number_or_vendor_never_matches():
    c = DupConn([PEST_BILL])
    assert _common.find_duplicate(c, "Acme Pest", None, 640.0) is None
    assert _common.find_duplicate(c, None, "2500417", 640.0) is None


# ── step 2 end to end ────────────────────────────────────────────────────────

class _Store:
    def download_to_temp(self, path):
        return Path("/nonexistent-tmp") / Path(path).name


def _wire(step2, monkeypatch, conn, extracted, text="INVOICE TEXT"):
    monkeypatch.setattr(step2, "init_db", lambda c=None: True)
    monkeypatch.setattr(step2, "open_db", lambda c=None: (conn, None, None))
    monkeypatch.setattr(step2, "save_db", lambda c, d=None, t=None: None)
    monkeypatch.setattr(step2, "get_or_default_store", lambda s=None: _Store())
    monkeypatch.setattr(step2, "extract_pdf_text", lambda p, max_pages=10: text)
    monkeypatch.setattr(step2, "call_llm", lambda cfg, t: extracted)


def _row(**kw):
    base = {"id": 7, "inbox_path": "Invoices/Inbox/Acme Solar/a.pdf", "vendor_name": "Acme Solar",
            "historical": False, "classification": "invoice", "intake_note": None,
            "email_received_at": "2026-11-05T10:00:00+00:00"}
    base.update(kw)
    return base


GOOD = {"vendor_name": "Acme Solar", "invoice_number": "A-100", "invoice_date": "2026-11-01",
        "due_date": "2026-12-01", "amount_due": 100.0, "currency": "USD"}


def _update(conn):
    assert len(conn.updates) == 1, conn.updates
    sql, params = conn.updates[0]
    return sql, params


def test_address_as_vendor_keeps_step1_name_and_is_not_filed_under_it(step2, monkeypatch):
    """Production row 347: a street address overwrote the vendor."""
    conn = DupConn(parse_rows=[_row()])
    _wire(step2, monkeypatch, conn, dict(GOOD, vendor_name="4417 Fairhaven Street Suite 3"))
    step2.parse_invoices({"llcs": []})
    sql, params = _update(conn)
    assert params[0] == "Acme Solar"
    assert "pending_approval" in sql


def test_real_gemini_vendor_still_replaces_the_domain_guess(step2, monkeypatch):
    conn = DupConn(parse_rows=[_row(vendor_name="Acme-solar")])
    _wire(step2, monkeypatch, conn, dict(GOOD, vendor_name="Acme Solar Services"))
    step2.parse_invoices({"llcs": []})
    assert _update(conn)[1][0] == "Acme Solar Services"


def test_duplicate_lands_in_review_with_a_pointer(step2, monkeypatch):
    conn = DupConn(existing=[PEST_BILL], parse_rows=[_row(vendor_name="Acme Pest")])
    _wire(step2, monkeypatch, conn,
          {"vendor_name": "Acme Pest", "invoice_number": "2500417", "amount_due": "640.00",
           "invoice_date": "2026-11-02"})
    assert step2.parse_invoices({"llcs": []}) == 1
    sql, params = _update(conn)
    assert "status = ?" in sql and "classification = 'duplicate'" in sql
    assert "review" in params
    pointer = [p for p in params if isinstance(p, str) and p.startswith("Duplicate of invoice #41")]
    assert pointer, params


def test_historical_duplicate_goes_to_review_not_deleted_or_paid(step2, monkeypatch):
    """This test used to pin 'deleted' for a historical (backfill) duplicate.
    No screen shows a deleted row, so a wrong duplicate call on a backfilled
    bill was invisible; it now lands in review like any other duplicate."""
    conn = DupConn(existing=[SUNWARD], parse_rows=[_row(historical=True, vendor_name="Sunward Solar")])
    _wire(step2, monkeypatch, conn,
          {"vendor_name": "Sunward Solar", "invoice_number": "SW-8812", "amount_due": 18250})
    step2.parse_invoices({"llcs": []})
    sql, params = _update(conn)
    assert "classification = 'duplicate'" in sql
    assert "review" in params and "deleted" not in params and "paid" not in params
    assert any(str(p).startswith("Duplicate of invoice #40") for p in params if p)


def test_step2_passes_the_invoice_date_so_a_recurring_bill_is_not_flagged(step2, monkeypatch):
    conn = DupConn(existing=[dict(PEST_BILL, invoice_date="2026-10-02")],
                   parse_rows=[_row(vendor_name="Acme Pest")])
    _wire(step2, monkeypatch, conn,
          {"vendor_name": "Acme Pest", "invoice_number": "2500417", "amount_due": "640.00",
           "invoice_date": "2026-11-02"})
    step2.parse_invoices({"llcs": []})
    sql, params = _update(conn)
    assert "pending_approval" in sql and "classification = 'duplicate'" not in sql


def test_a_promoted_duplicate_is_not_flagged_again(step2, monkeypatch):
    """Promote sets classification='duplicate_ok'; without the bypass the row
    would bounce straight back to review forever."""
    conn = DupConn(existing=[PEST_BILL], parse_rows=[_row(classification="duplicate_ok")])
    _wire(step2, monkeypatch, conn,
          {"vendor_name": "Acme Pest", "invoice_number": "2500417", "amount_due": 640.0})
    step2.parse_invoices({"llcs": []})
    assert "pending_approval" in _update(conn)[0]


# ── item 9: normalisers ──────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("(1,234.56)", -1234.56),         # a credit — used to be NULL
    ("$1,234.56", 1234.56),
    ("USD 500", 500.0),
    ("1.234,56", 1234.56),            # European
    (640, 640.0),
    ("n/a", None),
    (None, None),
])
def test_amount_normaliser(step2, raw, expected):
    assert step2.normalise_amount(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("2026-11-02", "2026-11-02"), ("11/02/2026", "2026-11-02"), ("Nov 2, 2026", "2026-11-02"),
    ("2026-13-45", None), ("0001-01-01", None), ("garbage", None), (None, None),
])
def test_date_normaliser(step2, raw, expected):
    assert step2.normalise_date(raw) == expected


def test_long_invoice_sends_head_and_tail_so_the_total_is_seen(step2, monkeypatch):
    seen = {}
    monkeypatch.setattr(step2, "call_gemini_json",
                        lambda system, user, retries=0: seen.setdefault("user", user) and {})
    body = "HEADER vendor Acme\n" + ("line item filler\n" * 2000) + "TOTAL DUE $9,999.00"
    step2.call_llm({"llcs": []}, body)
    assert "HEADER vendor Acme" in seen["user"]
    assert "TOTAL DUE $9,999.00" in seen["user"], "the total sits at the END of a long invoice"
    assert len(seen["user"]) < 12_000


def test_all_null_extraction_is_an_error_not_a_parsed_invoice(step2, monkeypatch):
    conn = DupConn(parse_rows=[_row()])
    _wire(step2, monkeypatch, conn, {"vendor_name": None, "invoice_number": None, "amount_due": None})
    assert step2.parse_invoices({"llcs": []}) == 0
    sql, params = _update(conn)
    assert "status='error'" in sql and "no usable fields" in params[0]


def test_missing_amount_lands_with_a_needs_review_note(step2, monkeypatch):
    conn = DupConn(parse_rows=[_row(intake_note="Same filename as invoice #3 (status fetched) x")])
    _wire(step2, monkeypatch, conn, {"vendor_name": "Acme Solar", "invoice_number": "A-100"})
    step2.parse_invoices({"llcs": []})
    sql, params = _update(conn)
    note = [p for p in params if isinstance(p, str) and "Needs review" in p]
    assert note and "amount" in note[0]
    assert "Same filename as invoice #3" in note[0], "step 1's annotation is kept"


def test_a_reparse_that_reads_the_amount_clears_the_stale_warning(step2):
    assert step2._merge_note("Needs review: could not read the amount", None) is None
    assert step2._merge_note("keep me | Needs review: x", None) == "keep me"
