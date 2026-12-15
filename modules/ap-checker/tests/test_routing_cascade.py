"""
Tests for step4_file.py folder routing cascade.

Covers all 6 levels of the resolve_destination_folder cascade:
  1. DB vendor_folder (high confidence)
  2. VENDOR_MAP exact match
  3. Gemini LLM routing
  4. DB vendor_folder (low confidence)
  5. Auto-create new vendor folder
  6. _Unrouted fallback
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch, MagicMock


SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from step4_file import (
    resolve_destination_folder,
    _is_clean_vendor_name,
)


# ── Helper to make a row-like object ─────────────────────────────────────────

def _row(vendor_name="Test Vendor", vendor_folder=None, vendor_match_score=0):
    """Create a dict-like row for resolve_destination_folder."""
    return {
        "id": 1,
        "vendor_name": vendor_name,
        "vendor_folder": vendor_folder,
        "vendor_match_score": vendor_match_score,
        "inbox_path": "Invoices/Inbox/Test/test.pdf",
        "amount_due": 100.0,
    }


def _config():
    return {"matching": {"filing_confidence_threshold": 0.8, "llm_min_confidence": 0.5}}


# ── _is_clean_vendor_name ────────────────────────────────────────────────────

class TestIsCleanVendorName:
    def test_normal_name(self):
        assert _is_clean_vendor_name("Heliodyne") is True

    def test_short_name_rejected(self):
        assert _is_clean_vendor_name("AB") is False

    def test_unknown_prefix_rejected(self):
        assert _is_clean_vendor_name("Unknown_2024-01-01") is False

    def test_blank_rejected(self):
        assert _is_clean_vendor_name("") is False

    def test_none_rejected(self):
        assert _is_clean_vendor_name(None) is False


# ── Routing cascade levels ───────────────────────────────────────────────────

class TestRoutingCascade:
    """Test the 6-level routing cascade (Levels 0–6)."""

    def test_level0_super_high_confidence(self):
        """Level 0: score >= 0.85 + vendor_folder in DB → short-circuits before LLM."""
        row = _row(vendor_name="Heliodyne", vendor_folder="OM - Heliodyne", vendor_match_score=0.90)
        with patch("step4_file.list_invoices_folders") as mock_list, \
             patch("step4_file.resolve_folder_with_llm") as mock_llm:
            folder, method = resolve_destination_folder(
                row, {}, "Invoices", _config(), pdf_path=None, store=MagicMock()
            )
        assert folder == "OM - Heliodyne"
        assert "level-0" in method
        mock_list.assert_not_called()
        mock_llm.assert_not_called()

    def test_level0_not_triggered_below_threshold(self):
        """Level 0 does NOT fire when score < 0.85 (falls through to Level 1)."""
        row = _row(vendor_name="Heliodyne", vendor_folder="OM - Heliodyne", vendor_match_score=0.82)
        folder, method = resolve_destination_folder(
            row, {}, "Invoices", _config(), pdf_path=None, store=MagicMock()
        )
        assert folder == "OM - Heliodyne"
        assert "level-0" not in method
        assert "DB" in method

    def test_level1_db_high_confidence(self):
        """Level 1: DB vendor_folder with high score wins."""
        row = _row(vendor_name="Heliodyne", vendor_folder="OM - Heliodyne", vendor_match_score=0.95)
        folder, method = resolve_destination_folder(
            row, {}, "Invoices", _config(), pdf_path=None, store=MagicMock()
        )
        assert folder == "OM - Heliodyne"
        assert "DB" in method

    def test_level2_vendor_map_exact(self):
        """Level 2: VENDOR_MAP exact lowercase match."""
        row = _row(vendor_name="Heliodyne")
        vendor_map = {"heliodyne": "OM - Heliodyne"}
        folder, method = resolve_destination_folder(
            row, vendor_map, "Invoices", _config(), pdf_path=None, store=MagicMock()
        )
        assert folder == "OM - Heliodyne"
        assert "VENDOR_MAP" in method

    @patch("step4_file.resolve_folder_with_llm")
    @patch("step4_file.list_invoices_folders")
    def test_level3_gemini_routing(self, mock_list, mock_llm):
        """Level 3: Gemini picks the folder."""
        mock_list.return_value = ["OM - Heliodyne", "Legal - Recurrent"]
        mock_llm.return_value = ("OM - Heliodyne", 0.85, "Vendor match")
        row = _row(vendor_name="Some New Vendor")
        folder, method = resolve_destination_folder(
            row, {}, "Invoices", _config(), pdf_path=None, store=MagicMock()
        )
        assert folder == "OM - Heliodyne"
        assert "Gemini" in method

    @patch("step4_file.resolve_folder_with_llm")
    @patch("step4_file.list_invoices_folders")
    def test_level4_low_confidence_db_folder(self, mock_list, mock_llm):
        """Level 4: Falls back to DB folder with low score when Gemini fails."""
        mock_list.return_value = ["OM - Heliodyne"]
        mock_llm.return_value = (None, 0.0, "No match")
        row = _row(vendor_name="Heliodyne", vendor_folder="OM - Heliodyne", vendor_match_score=0.3)
        folder, method = resolve_destination_folder(
            row, {}, "Invoices", _config(), pdf_path=None, store=MagicMock()
        )
        assert folder == "OM - Heliodyne"
        assert "low-confidence" in method

    @patch("step4_file.resolve_folder_with_llm")
    @patch("step4_file.list_invoices_folders")
    def test_level5_unknown_vendor_is_not_auto_created(self, mock_list, mock_llm):
        """Level 5 used to auto-create a folder for any clean-looking name; a
        street address Gemini read as the vendor became a folder (WS8 item 5).
        An unknown name now goes to _Unrouted for a human to map."""
        mock_list.return_value = ["Other Vendor"]
        mock_llm.return_value = (None, 0.0, "No match")
        row = _row(vendor_name="Brand New Solar Co")
        folder, method = resolve_destination_folder(
            row, {}, "Invoices", _config(), pdf_path=None, store=MagicMock()
        )
        assert folder == "_Unrouted"
        assert "vendor-map" in method

    @patch("step4_file.resolve_folder_with_llm")
    @patch("step4_file.list_invoices_folders")
    def test_level5_known_folder_matches_by_normalised_name(self, mock_list, mock_llm):
        mock_list.return_value = ["Brand New Solar"]
        mock_llm.return_value = (None, 0.0, "No match")
        row = _row(vendor_name="Brand New Solar Co")
        folder, method = resolve_destination_folder(
            row, {}, "Invoices", _config(), pdf_path=None, store=MagicMock()
        )
        assert folder == "Brand New Solar"
        assert "known folder" in method

    @patch("step4_file.resolve_folder_with_llm")
    @patch("step4_file.list_invoices_folders")
    def test_level6_unrouted_for_garbage_name(self, mock_list, mock_llm):
        """Level 6: _Unrouted for unresolvable vendor names."""
        mock_list.return_value = ["Other Vendor"]
        mock_llm.return_value = (None, 0.0, "No match")
        row = _row(vendor_name="Unknown_2024-01-01")
        folder, method = resolve_destination_folder(
            row, {}, "Invoices", _config(), pdf_path=None, store=MagicMock()
        )
        assert folder == "_Unrouted"
        assert "unrouted" in method.lower()