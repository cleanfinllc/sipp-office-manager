"""
Tests for step2_parse.py normalisation helpers.

Covers normalise_amount, normalise_date, and resolve_llc.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from step2_parse import normalise_amount, normalise_date, resolve_llc


# ── normalise_amount ──────────────────────────────────────────────────────────

class TestNormaliseAmount:
    def test_integer(self):
        assert normalise_amount(100) == 100.0

    def test_float(self):
        assert normalise_amount(1234.56) == 1234.56

    def test_string_with_dollar(self):
        assert normalise_amount("$1,234.56") == 1234.56

    def test_string_with_euro(self):
        # Was pinned as 50000.0 ("comma treated as stripped") — that was the
        # defect: a European decimal comma turned 500,00 into fifty thousand.
        # core.money.parse_amount reads it as 500.00 (WS8 item 9).
        assert normalise_amount("€500,00") == 500.0

    def test_parenthesised_amount_is_a_negative_credit(self):
        assert normalise_amount("(1,234.56)") == -1234.56

    def test_currency_code_prefix(self):
        assert normalise_amount("USD 500") == 500.0

    def test_string_plain_number(self):
        assert normalise_amount("2500") == 2500.0

    def test_none_returns_none(self):
        assert normalise_amount(None) is None

    def test_empty_string(self):
        assert normalise_amount("") is None

    def test_garbage_string(self):
        assert normalise_amount("not a number") is None

    def test_string_with_spaces(self):
        assert normalise_amount("$ 1 000.50") == 1000.50


# ── normalise_date ────────────────────────────────────────────────────────────

class TestNormaliseDate:
    def test_already_iso(self):
        assert normalise_date("2024-03-15") == "2024-03-15"

    def test_us_format_slash(self):
        assert normalise_date("03/15/2024") == "2024-03-15"

    def test_us_format_short_year(self):
        assert normalise_date("03/15/24") == "2024-03-15"

    def test_long_month(self):
        assert normalise_date("March 15, 2024") == "2024-03-15"

    def test_short_month(self):
        assert normalise_date("Mar 15, 2024") == "2024-03-15"

    def test_day_month_year(self):
        assert normalise_date("15-Mar-2024") == "2024-03-15"

    def test_none_returns_none(self):
        assert normalise_date(None) is None

    def test_empty_returns_none(self):
        assert normalise_date("") is None

    def test_garbage_returns_none(self):
        assert normalise_date("not-a-date") is None


# ── resolve_llc ───────────────────────────────────────────────────────────────

class TestResolveLlc:
    @pytest.fixture
    def config(self):
        return {
            "llcs": [
                "Entity 1 LLC",
                "Entity 2 LLC",
                "Entity 3 LLC",
            ],
            "llc_aliases": {
                "Entity1": "Entity 1 LLC",
                "Entity2": "Entity 2 LLC",
                "Entity3": "Entity 3 LLC",
            },
        }

    def test_exact_llc_match(self, config):
        result = resolve_llc("Some Company", "Entity 1 LLC", config)
        assert result == "Entity 1 LLC"

    def test_alias_match_from_billed_to(self, config):
        result = resolve_llc("Entity1 Solar", None, config)
        assert result == "Entity 1 LLC"

    def test_alias_match_from_billed_to_llc(self, config):
        result = resolve_llc(None, "Entity2 Project", config)
        assert result == "Entity 2 LLC"

    def test_no_match_returns_as_is(self, config):
        result = resolve_llc("Unknown Corp", "Some Other LLC", config)
        assert result == "Some Other LLC"

    def test_none_inputs(self, config):
        result = resolve_llc(None, None, config)
        assert result is None