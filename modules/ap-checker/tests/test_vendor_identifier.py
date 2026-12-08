"""Tests for identify_vendor_for_intake (Tier 4.1)."""
import pytest
from unittest.mock import patch


@pytest.fixture
def mock_gemini():
    with patch("core.gemini_helper.call_gemini_json") as m:
        yield m


def _import_vendor():
    import importlib
    import sys
    import os
    scripts = os.path.join(os.path.dirname(__file__), "..", "scripts")
    scripts = os.path.normpath(scripts)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import _common
    importlib.reload(_common)
    return _common.identify_vendor_for_intake


def test_returns_vendor_and_confidence(mock_gemini):
    mock_gemini.return_value = {"vendor": "Acme Solar Co", "confidence": 0.92}
    fn = _import_vendor()
    vendor, conf = fn("invoices@acme.com", "Invoice #1234")
    assert vendor == "Acme Solar Co"
    assert conf == 0.92


def test_returns_unknown_on_gemini_failure(mock_gemini):
    mock_gemini.return_value = None
    fn = _import_vendor()
    # sender has no extractable domain → falls through to "Unknown"
    vendor, conf = fn("", "Hello")
    assert vendor == "Unknown"
    assert conf == 0.0


def test_handles_malformed_response(mock_gemini):
    mock_gemini.return_value = {"wrong_key": "value"}
    fn = _import_vendor()
    # sender has no extractable domain → falls through to "Unknown"
    vendor, conf = fn("", "Test")
    assert vendor == "Unknown"
    assert conf == 0.0


def test_uses_pdf_text_when_provided(mock_gemini):
    mock_gemini.return_value = {"vendor": "SolarCo", "confidence": 0.85}
    fn = _import_vendor()
    vendor, conf = fn("", "file.pdf", pdf_text="Invoice from SolarCo Inc")
    assert vendor == "SolarCo"
    # Verify the function was called (pdf_text was passed)
    assert mock_gemini.called