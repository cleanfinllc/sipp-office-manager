"""Entity resolution: invoice-number normalisation, near misses, vendor keys.

These are the two defects the orchestrator exists to fix (measured
2026-12-02): a one-vendor-four-spellings ILIKE that missed half the rows, and
an exact-match invoice number that answered "not processed" for a transposed
typo of an invoice that was filed and paid. Synthetic names throughout.
"""
from __future__ import annotations

import pytest

from core.orchestrator import entities as E


@pytest.mark.parametrize("raw,norm", [
    ("48213A", "48213A"),
    (" inv-48213a ", "48213A"),
    ("Invoice #7401", "7401"),
    ("No. 00412", "00412"),
    ("", ""),
    (None, ""),
])
def test_normalize_invoice_number(raw, norm):
    assert E.normalize_invoice_number(raw) == norm


@pytest.mark.parametrize("asked,found,kind", [
    ("48123A", "48213A", "transposed digits"),
    ("7410", "7401", "transposed digits"),
    ("4410", "4411", "one character different"),
    ("44100", "4410", "one character missing"),
    ("441", "4410", "one extra character"),
    ("4410", "4410", ""),          # identical is a match, not a near miss
    ("4410", "9910", ""),          # two edits is a different invoice
    ("12", "21", ""),              # too short to call a near miss
])
def test_near_miss_kind(asked, found, kind):
    assert E.near_miss_kind(asked, found) == kind


def test_edit_distance_counts_an_adjacent_swap_as_one():
    assert E.edit_distance("48123A", "48213A") == 1
    assert E.edit_distance("abc", "abc") == 0
    assert E.edit_distance("abcdef", "uvwxyz", limit=2) == 3   # bounded


@pytest.mark.parametrize("spelling", [
    "Heliodyne Electric Company", "HELIODYNE ELECTRIC CO", "Heliodyne-Electric",
    "heliodyne electric, inc.",
])
def test_vendor_key_collapses_spellings(spelling):
    assert E.vendor_key(spelling) == E.vendor_key("Heliodyne Electric")


def test_vendor_key_collapses_a_hyphenated_initialism():
    assert E.vendor_key("A-B Electric Company") == E.vendor_key("AB Electric")
    assert E.vendor_key("A-BELECTRIC COMPANY") == E.vendor_key("AB Electric")


def _candidates(*names):
    out = {}
    for n in names:
        k = E.vendor_key(n)
        out.setdefault(k, E.VendorMatch(key=k, canonical=n)).names.add(n)
    return out


def test_resolve_vendor_exact_key_wins():
    c = _candidates("Heliodyne Electric Company", "Pine Hollow Washers")
    r = E.resolve_vendor("heliodyne electric", c)
    assert r.unique is not None and r.unique.canonical == "Heliodyne Electric Company"


def test_resolve_vendor_reports_ambiguity_instead_of_guessing():
    c = _candidates("Acme Pest North", "Acme Pest South")
    r = E.resolve_vendor("Acme Pest", c)
    assert r.ambiguous and r.unique is None
    assert {m.canonical for m in r.matches} == {"Acme Pest North", "Acme Pest South"}


def test_resolve_vendor_tolerates_a_close_spelling():
    c = _candidates("Fairhaven Panel Washers")
    assert E.resolve_vendor("Fairhaven Panel Washrs", c).unique is not None


def test_resolve_vendor_unknown_is_empty():
    assert E.resolve_vendor("Nobody Ever Heard Of", _candidates("Maplewood Mowing")).matches == []


def test_vendor_candidates_groups_every_source(monkeypatch):
    from tests.support.fake_db import FakeConn

    monkeypatch.setattr(E, "internal_domains", lambda: {"ours.example"})
    om = FakeConn().route("FROM vendor_contacts", [
        {"vendor_id": 7, "company_name": "Heliodyne Electric", "dispatch_email": "x@helio.example"},
    ]).route("FROM invoice_history", [{"vendor_name": "HELIODYNE ELECTRIC CO"}])
    ap = FakeConn().route("FROM invoices", [
        {"vendor_name": "Heliodyne-Electric Company", "email_sender": "Billing <b@helio.example>"},
        {"vendor_name": "Heliodyne Electric", "email_sender": "Me <me@ours.example>"},
    ])
    c = E.vendor_candidates(om, ap)
    assert list(c) == [E.vendor_key("Heliodyne Electric")]
    m = c[E.vendor_key("Heliodyne Electric")]
    assert m.canonical == "Heliodyne Electric"          # dispatch directory spelling
    assert len(m.names) == 3
    assert m.domains == {"helio.example"}               # our own domain is not the vendor's
    assert m.vendor_ids == {7}
