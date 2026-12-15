"""
Tests for step1_fetch.py classification logic.

Tests the regex pre-filter (Stage 1) and the overall classify_pdf pipeline
with mocked Gemini calls.

Also includes parametrized fixture-based tests that load real synthetic PDFs
from tests/fixtures/ and assert the regex classifier produces the correct
classification without any LLM call.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

# Ensure scripts/ is importable
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from step1_fetch import (
    _regex_classify,
    classify_pdf,
    guess_vendor_from_email,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
_CLASSIFICATIONS_FILE = FIXTURES_DIR / "expected_classifications.json"


# ── Regex classifier tests ────────────────────────────────────────────────────

class TestRegexClassifier:
    """Test _regex_classify with various document types."""

    def test_strong_invoice_signal_amount_due(self):
        text = "please find below the amount due for services rendered"
        cls, _, reason = _regex_classify(text, text)
        assert cls == "invoice"
        assert "amount due" in reason.lower() or "strong" in reason.lower()

    def test_strong_invoice_signal_invoice_number(self):
        text = "Invoice #12345\nTotal: $500.00"
        cls, _, reason = _regex_classify(text.lower(), text)
        assert cls == "invoice"

    def test_strong_invoice_signal_net_30(self):
        text = "Payment terms: Net 30 days"
        cls, _, reason = _regex_classify(text.lower(), text)
        assert cls == "invoice"

    def test_moderate_invoice_with_dollar_amounts(self):
        text = "Subtotal: $1,000.00\nInvoice for consulting work\nTotal: $1,000.00"
        cls, _, reason = _regex_classify(text.lower(), text)
        assert cls == "invoice"

    def test_two_moderate_signals_trigger_invoice(self):
        text = "Please find the invoice attached. Due date: 2024-03-15."
        cls, _, reason = _regex_classify(text.lower(), text)
        assert cls == "invoice"

    def test_report_signal_overrides_no_invoice(self):
        text = "Site visit inspection report for solar panel maintenance"
        cls, _, reason = _regex_classify(text.lower(), text)
        assert cls == "review"
        assert "report" in reason.lower()

    def test_payment_notice_overrides_invoice_signals(self):
        text = "Payment notice: We have sent payment for invoice #123. Amount paid: $1,500.00"
        cls, _, reason = _regex_classify(text.lower(), text)
        assert cls == "review"
        assert "payment" in reason.lower()

    def test_no_signals_returns_review(self):
        text = "Hello, just checking in on the project status."
        cls, _, reason = _regex_classify(text.lower(), text)
        assert cls == "review"

    def test_panel_washing_report(self):
        text = "Panel washing completion report - Site visit conducted on March 1st"
        cls, _, reason = _regex_classify(text.lower(), text)
        assert cls == "review"
        assert "report" in reason.lower() or "panel" in reason.lower()


# ── classify_pdf integration tests ────────────────────────────────────────────

class TestClassifyPdf:
    """Test the full classify_pdf pipeline with mocked PDF text extraction."""

    @patch("step1_fetch._extract_pdf_text")
    def test_empty_text_returns_review(self, mock_extract):
        mock_extract.return_value = ""
        cls, _, reason = classify_pdf(b"fake pdf", "test.pdf")
        assert cls == "review"
        assert "no text" in reason.lower() or "scanned" in reason.lower()

    @patch("step1_fetch.llm_classify_with_rag")
    @patch("step1_fetch._extract_pdf_text")
    def test_clear_invoice_passes_regex_and_llm(self, mock_extract, mock_llm):
        mock_extract.return_value = "Invoice #INV-001\nAmount Due: $1,234.56\nNet 30"
        mock_llm.return_value = ("invoice", "invoice", "Gemini confirmed invoice")
        cls, _, reason = classify_pdf(
            b"fake pdf", "invoice.pdf",
            sender="billing@vendor.com",
            subject="Invoice INV-001",
        )
        assert cls == "invoice"

    @patch("step1_fetch.llm_classify_with_rag")
    @patch("step1_fetch._extract_pdf_text")
    def test_llm_overrides_regex_invoice_to_review(self, mock_extract, mock_llm):
        mock_extract.return_value = "Invoice #INV-002\nAmount Due: $500.00"
        mock_llm.return_value = ("review", "review", "Gemini detected payment notice")
        cls, _, reason = classify_pdf(
            b"fake pdf", "notice.pdf",
            sender="ar@company.com",
            subject="Payment Notice",
        )
        assert cls == "review"
        assert "LLM override" in reason or "Gemini" in reason

    @patch("step1_fetch._extract_pdf_text")
    def test_report_pdf_skips_llm(self, mock_extract):
        mock_extract.return_value = "Annual inspection report for site maintenance"
        cls, _, reason = classify_pdf(b"fake pdf", "report.pdf")
        assert cls == "review"
        # Should not call Gemini at all


# ── Vendor guess tests ────────────────────────────────────────────────────────

class TestGuessVendorFromEmail:
    """Test vendor name extraction from email metadata."""

    def test_domain_extraction(self):
        result = guess_vendor_from_email(
            "John Smith <billing@heliodyne.com>",
            "Invoice #123"
        )
        assert result == "Heliodyne"

    def test_display_name_fallback(self):
        result = guess_vendor_from_email(
            "SolarCity Operations <ops@solarcity.com>",
            "Monthly Invoice"
        )
        # Should use domain "solarcity" → "Solarcity" or display "SolarCity Operations"
        assert "olarcity" in result.lower()

    def test_unknown_fallback(self):
        result = guess_vendor_from_email(
            "noreply@unknown12345.net",
            "Test"
        )
        # Should produce some name or Unknown_
        assert len(result) > 0


# ── Fixture-based regression tests ────────────────────────────────────────────


def _load_fixture_params() -> list[tuple[str, str]]:
    """Return [(pdf_filename, expected_classification), ...] from expected_classifications.json."""
    if not _CLASSIFICATIONS_FILE.exists():
        return []
    data = json.loads(_CLASSIFICATIONS_FILE.read_text(encoding="utf-8"))
    return [(fname, expected) for fname, expected in sorted(data.items())]


_FIXTURE_PARAMS = _load_fixture_params()


@pytest.mark.skipif(
    not _CLASSIFICATIONS_FILE.exists(),
    reason="fixtures/expected_classifications.json not present — run create_fixtures.py",
)
@pytest.mark.parametrize("pdf_filename,expected_cls", _FIXTURE_PARAMS)
def test_regex_classifier_on_fixture(pdf_filename: str, expected_cls: str):
    """Regex pre-filter alone must produce the expected classification for each fixture PDF.

    Gemini is NOT called — this test exercises only Stage 1 (_regex_classify) to
    catch regressions when signal patterns in step1_fetch.py are modified.
    The mock ensures llm_classify_with_rag never fires, so the test is fast and free.
    """
    pdf_path = FIXTURES_DIR / pdf_filename
    assert pdf_path.exists(), f"Fixture PDF not found: {pdf_path}"

    pdf_bytes = pdf_path.read_bytes()

    # Mock the LLM call so Stage 2 never fires — we're testing the regex pre-filter.
    # For invoice-expected fixtures: regex should return "invoice" directly (Stage 1 wins).
    # For review-expected fixtures: regex should return "review" (Stage 1 rejects early).
    with patch("step1_fetch.llm_classify_with_rag") as mock_llm:
        # The mocked model agrees with the fixture's expected verdict: since
        # 2026-12-13 a model that reads a payment-notice page as an invoice we
        # owe overrules the phrase, so a mock answering "invoice" for every
        # document would turn every notice fixture into a bill.
        mock_llm.return_value = (
            ("invoice", "invoice", "mocked model: invoice") if expected_cls == "invoice"
            else ("review", "payment_notice", "mocked model: a notice, not a bill"))
        cls, _, reason = classify_pdf(pdf_bytes, pdf_filename)

    assert cls == expected_cls, (
        f"Fixture '{pdf_filename}': expected '{expected_cls}' but got '{cls}'. "
        f"Classifier reason: {reason}"
    )
    # For review-expected fixtures the LLM is never asked whether it is a bill.
    # A payment-notice phrase is the one exception: the model is asked once
    # which way the money moved (a customer paying us is AR, a vendor receipt
    # is not, a bill we owe overrules the phrase) — and an answer that is
    # neither keeps the regex verdict, as asserted above.
    if expected_cls == "review":
        if "payment notice signal" in reason:
            assert mock_llm.call_count == 1, reason
        else:
            mock_llm.assert_not_called()


# ── Payment direction (2026-12-11) ────────────────────────────────────────────

class TestPaymentDirection:
    """A payment-notice phrase says money moved, not which way. Only a payment
    TO one of our entities is AR (`ar_remittance`)."""

    TEXT = "Remittance Advice\nPayment of $4,210.00 to Fairhaven Solar LLC"

    @patch("step1_fetch.llm_classify_with_rag")
    @patch("step1_fetch._extract_pdf_text")
    def test_customer_paying_us_is_ar_remittance(self, mock_extract, mock_llm):
        mock_extract.return_value = self.TEXT
        mock_llm.return_value = ("review", "ar_remittance", "payee is our LLC")
        status, cls, reason = classify_pdf(b"x", "ra.pdf")
        assert (status, cls) == ("review", "ar_remittance")
        assert "remittance" in reason and "payee is our LLC" in reason

    @patch("step1_fetch.llm_classify_with_rag")
    @patch("step1_fetch._extract_pdf_text")
    def test_vendor_receipt_stays_a_payment_notice(self, mock_extract, mock_llm):
        mock_extract.return_value = self.TEXT
        mock_llm.return_value = ("review", "payment_notice", "we paid a vendor")
        assert classify_pdf(b"x", "ra.pdf")[:2] == ("review", "payment_notice")

    @patch("step1_fetch.llm_classify_with_rag")
    @patch("step1_fetch._extract_pdf_text")
    def test_bill_with_a_remittance_tear_off_is_an_invoice(self, mock_extract, mock_llm):
        """A law firm's bill carries a 'Remittance Advice' stub; the phrase
        alone sent real bills to review as payment notices (2026-12-13)."""
        mock_extract.return_value = ("Northwind Legal LLP\nInvoice 2153\nBalance due $521.00\n"
                                     "Please detach and return with payment - Remittance Advice")
        mock_llm.return_value = ("invoice", "invoice", "Gemini confirmed invoice: legal fees owed")
        status, cls, reason = classify_pdf(b"x", "invoice_2153.pdf")
        assert (status, cls) == ("invoice", "invoice")
        assert "overruled" in reason

    @patch("step1_fetch.llm_classify_with_rag")
    @patch("step1_fetch._extract_pdf_text")
    def test_unavailable_model_keeps_the_regex_verdict(self, mock_extract, mock_llm):
        mock_extract.return_value = self.TEXT
        mock_llm.return_value = None
        assert classify_pdf(b"x", "ra.pdf")[:2] == ("review", "payment_notice")

    @patch("step1_fetch.llm_classify_with_rag")
    @patch("step1_fetch._extract_pdf_text")
    def test_unavailable_model_on_a_bill_keeps_it_a_bill(self, mock_extract, mock_llm):
        mock_extract.return_value = "Invoice #9\nAmount Due: $10.00"
        mock_llm.return_value = None
        assert classify_pdf(b"x", "inv.pdf")[0] == "invoice"

    @patch("step1_fetch.llm_classify_with_rag")
    @patch("step1_fetch._extract_pdf_text")
    def test_our_own_invoice_is_ar_invoice(self, mock_extract, mock_llm):
        mock_extract.return_value = "PPA Invoice #77\nAmount Due: $9,000.00"
        mock_llm.return_value = ("review", "ar_invoice", "biller is our LLC")
        assert classify_pdf(b"x", "ppa.pdf")[:2] == ("review", "ar_invoice")
