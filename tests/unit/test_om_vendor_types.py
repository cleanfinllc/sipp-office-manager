"""Vendor → cost type comes from tenant config, in one reader.

fetch-qbo-costs, fetch-new-invoices and setup-om-db each hardcoded this
tenant's vendor names ("which vendor is preventive maintenance", "which ones
QBO already covers") although om-config's vendor_type_map held the same facts.
Synthetic vendors here; the real ones are config/local.
"""
from __future__ import annotations

from core.om_vendor_types import (
    QBO_SOURCED_COST_TYPES, cost_type_for_vendor, qbo_covered_vendors, vendor_keywords)

CFG = {"paths": {"vendor_type_map": {
    "acme o&m": "Preventative Maintenance",
    "shield insurance": "Insurance",
    "ledger bros": "Accounting / Admin",
    "green mow": "Vegetation / Pest Control",
    "_note": "ignored",
}}}


def test_keywords_per_cost_type_in_config_order():
    assert vendor_keywords(CFG, "Preventative Maintenance") == ["acme o&m"]
    assert vendor_keywords(CFG, "Insurance") == ["shield insurance"]
    assert vendor_keywords(CFG, "Nope") == []


def test_qbo_covered_is_every_vendor_of_a_qbo_sourced_type():
    assert qbo_covered_vendors(CFG) == ["acme o&m", "shield insurance", "ledger bros"]
    assert "Vegetation / Pest Control" not in QBO_SOURCED_COST_TYPES


def test_cost_type_lookup_is_case_insensitive_substring_first_match():
    assert cost_type_for_vendor(CFG, "ACME O&M, Inc.") == "Preventative Maintenance"
    assert cost_type_for_vendor(CFG, "Green Mow LLC") == "Vegetation / Pest Control"
    assert cost_type_for_vendor(CFG, "someone else") is None


def test_missing_config_degrades_to_nothing_never_a_guess():
    assert vendor_keywords(None, "Insurance") == []
    assert qbo_covered_vendors({}) == []
    assert cost_type_for_vendor({"paths": {}}, "acme") is None
