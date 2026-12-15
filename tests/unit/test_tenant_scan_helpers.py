"""The tenant-data scan's helpers, driven with made-up data.

``test_no_tenant_data_in_tracked_files.py`` needs config/local and skips on a
clean clone, so on its own it cannot show that its checks are able to find
anything. These tests run everywhere: each plants the shape of a leak that
reached the first public tree (2026-12-14) and asserts the helper sees it, and
that the ordinary text next to it stays quiet.
"""
from __future__ import annotations

import zipfile

import pytest

from tests.support import tenant_terms as scan


# ── documents are read as documents ──────────────────────────────────────────

def test_a_name_inside_a_pdf_is_found_only_by_extracting_its_text(tmp_path):
    """Three real site names sat in PDF fixtures: the scan read the compressed
    bytes as text, where no name is spelled out."""
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "Service at Quillfeather Ridge Array")
    doc.set_metadata({"author": "Marrowgate Field Services"})
    path = tmp_path / "invoice.pdf"
    doc.save(path, deflate=True)
    doc.close()
    assert b"Quillfeather" not in path.read_bytes()          # what the old scan saw
    text = scan.document_text(path)
    assert "Quillfeather Ridge Array" in text
    assert "Marrowgate Field Services" in text               # metadata is part of the file


def test_a_name_inside_a_word_file_is_found(tmp_path):
    path = tmp_path / "notes.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml",
                   "<w:document><w:t>Quillfeather</w:t><w:t>Ridge &amp; Co</w:t></w:document>")
    text = " ".join(scan.document_text(path).split())
    assert "Quillfeather Ridge & Co" in text


def test_an_unknown_document_type_is_refused_not_skipped(tmp_path):
    path = tmp_path / "x.bin"
    path.write_bytes(b"\0")
    with pytest.raises(ValueError):
        scan.document_text(path)


# ── the short form of a long name ────────────────────────────────────────────

def test_the_everyday_two_word_name_is_derived_from_the_long_one():
    phrases = scan.short_phrases_of({"7Q Electrical Services Inc", "Brackenmoor ZK Solar LLC"})
    assert "7Q Electrical" in phrases
    assert "ZK Solar" in phrases and "Brackenmoor ZK" in phrases
    # an ordinary neighbour, a company suffix and a number name nobody
    assert "Electrical Services" not in phrases
    assert not any(p.endswith((" LLC", " Inc")) for p in phrases)
    assert scan.short_phrases_of({"Site 12 Solar"}) == set()


def test_a_short_pair_is_a_name_in_capitals_and_vocabulary_in_lower_case():
    pattern = scan.phrases_pattern({"ZK Solar"})
    assert pattern.search("billed by Brackenmoor ZK Solar LLC")
    assert pattern.search("BRACKENMOOR ZK SOLAR LLC")
    assert pattern.search("# the ZK\n# Solar fixture")        # wrapped in a comment
    assert not pattern.search("a mid-size ZK solar portfolio")
    assert not pattern.search("XZK Solar")                    # inside a longer word


def test_trade_words_do_not_make_a_pair_a_name():
    assert scan.short_phrases_of({"Brackenmoor Monthly PPA Invoice", "Senior Term Loan A"}) \
        <= {"Loan A"}


# ── figures ──────────────────────────────────────────────────────────────────

def test_a_figure_is_the_same_figure_in_any_digit_grouping():
    """A real balance was written 12_345.67 in a test while the private list
    held "12,345.67": no literal match."""
    figures = {scan.canonical_number("61,307.42")}
    for text in ("balance = 61_307.42", "paid $61,307.42 on", "61307.42", "(61,307.420)"):
        assert scan.figures_in(text, figures), text
    for text in ("61307.43", "161,307.42", "61,307.421", "v61307.42b"):
        assert not scan.figures_in(text, figures), text


def test_only_a_specific_figure_counts():
    yes = ["61307.42", "18650", "148902.3", "123000", "91.25"]
    no = ["2026", "500", "25000", "100000", "0.21", "7.45", "30", "1000000"]
    assert all(scan.is_distinctive_figure(scan.canonical_number(v)) for v in yes)
    assert not any(scan.is_distinctive_figure(scan.canonical_number(v)) for v in no)


# ── locations ────────────────────────────────────────────────────────────────

SITES = {(41.2371, -96.0418), (41.2402, -96.0377), (41.2299, -96.0511),
         (38.9012, -77.2630), (27.7741, -82.6402)}


def test_coordinates_are_read_from_tuples_and_from_keyed_fields():
    text = ('sites = [(41.2371, -96.0418)]\n'
            '{"latitude": 38.9012, "name": "x", "longitude": -77.2630}\n'
            'ratio = 0.21, 0.35\n')
    assert scan.coordinate_pairs(text) == {(41.2371, -96.0418), (38.9012, -77.2630)}


def test_a_point_beside_a_real_site_is_that_site():
    assert scan.near_a_site({(41.2380, -96.0400)}, SITES) == {(41.2380, -96.0400)}
    assert scan.near_a_site({(44.0, -100.0)}, SITES) == set()


def test_real_locations_moved_by_one_offset_are_still_the_real_map():
    """Thirteen site locations were published with 0.5 added to every latitude
    and 0.8 to every longitude. No coordinate matched; the map did."""
    moved = {(round(lat + 0.5, 4), round(lon + 0.8, 4)) for lat, lon in SITES}
    assert scan.near_a_site(moved, SITES) == set()            # the proximity check is blind to it
    found = scan.shifted_copies(moved, SITES)
    assert found and found[0]["points"] == len(SITES)
    assert found[0]["offset"] == (0.5, 0.8)


def test_keeping_the_shape_of_one_cluster_is_caught_too():
    """Re-centring a cluster on a round number keeps the offsets BETWEEN its
    sites, which is the same disclosure one cluster at a time."""
    cluster = sorted(SITES)[2:]                                # the three neighbouring sites
    lat0, lon0 = cluster[0]
    recentred = {(round(40.0 + lat - lat0, 4), round(-105.0 + lon - lon0, 4)) for lat, lon in cluster}
    assert scan.shifted_copies(recentred, SITES)


def test_an_invented_layout_is_quiet():
    invented = {(40.00, -105.00), (40.07, -104.91), (39.88, -105.12), (40.15, -105.20),
                (33.00, -112.00), (33.11, -112.09), (32.86, -111.93)}
    assert scan.shifted_copies(invented, SITES) == []
    # two points always differ from two sites by SOME offset; that proves nothing
    assert scan.shifted_copies({(10.0, 10.0), (20.0, 20.0)}, SITES) == []


# ── account endings ──────────────────────────────────────────────────────────

def test_a_real_ending_is_found_where_an_account_is_written():
    """Five real account endings sat in 18 files; four digits is below the
    six-digit rule for a full account number."""
    real = {"4417"}
    for text in ("Reserve - x4417", "XXXXXX4417", "acct ****4417", "account ending in 4417",
                 '"4417": ("Bank", "Entity")', "{'acct_last4': '4417'}", "ACCOUNT NUMBER: 4417",
                 "TRANSFER TO DDA 4417"):
        assert scan.suffixes_in(text, real) == {"4417"}, text
    for text in ("paid $4417 in fees", "run #4417", "x44170", "line 4417 of the log", "id=4417"):
        assert scan.suffixes_in(text, real) == set(), text
    assert scan.suffixes_in("Reserve - x7001", real) == set()


# ── a template that follows the real config record by record ────────────────

REAL_ENTITIES = {"entities": [
    {"id": "a", "system_kw_dc": 1234.5, "ppa_rate_per_kwh": 0.1875, "cf_default_pct": 27.5, "active": 1},
    {"id": "b", "system_kw_dc": 410.0, "ppa_rate_per_kwh": 0.0940, "cf_default_pct": 24.0, "active": 1},
    {"id": "c", "system_kw_dc": 2890.0, "ppa_rate_per_kwh": 0.2210, "cf_default_pct": 29.0, "active": 0},
    {"id": "d", "system_kw_dc": 75.0, "ppa_rate_per_kwh": 0.1320, "cf_default_pct": 22.0, "active": 1}]}


def test_a_rounded_copy_of_the_real_records_is_found():
    """No name and no exact figure: every size and price is a few percent off,
    in the real order. That is the real portfolio, and no other check sees it."""
    rounded = {"entities": [
        {"id": "entity_001", "system_kw_dc": 1250.0, "ppa_rate_per_kwh": 0.19, "cf_default_pct": 27.5, "active": 1},
        {"id": "entity_002", "system_kw_dc": 400.0, "ppa_rate_per_kwh": 0.09, "cf_default_pct": 24.0, "active": 1},
        {"id": "entity_003", "system_kw_dc": 2900.0, "ppa_rate_per_kwh": 0.22, "cf_default_pct": 29.0, "active": 0},
        {"id": "entity_004", "system_kw_dc": 80.0, "ppa_rate_per_kwh": 0.13, "cf_default_pct": 22.0, "active": 1}]}
    found = scan.mirrored_records(rounded, REAL_ENTITIES)
    assert [f["list"] for f in found] == ["entities"]
    assert found[0]["close"] == found[0]["compared"] == 12      # the 0/1 flags are not counted


def test_an_invented_example_is_quiet():
    invented = {"entities": [
        {"id": "entity_001", "system_kw_dc": 640.0, "ppa_rate_per_kwh": 0.142, "cf_default_pct": 27.0, "active": 1},
        {"id": "entity_002", "system_kw_dc": 1480.0, "ppa_rate_per_kwh": 0.118, "cf_default_pct": 26.0, "active": 1},
        {"id": "entity_003", "system_kw_dc": 325.0, "ppa_rate_per_kwh": 0.096, "cf_default_pct": None, "active": 1}]}
    assert scan.mirrored_records(invented, REAL_ENTITIES) == []
    # two shared defaults in a short list prove nothing
    assert scan.mirrored_records({"entities": [{"cf_default_pct": 27.5, "hours": 12.0}]},
                                 REAL_ENTITIES) == []


def test_a_nested_record_list_is_compared_too():
    real = {"payments": {"2026-04": [{"amount": 23870.0, "due_day": 25}, {"amount": 18410.0, "due_day": 25},
                                      {"amount": 63200.0, "due_day": 25}]}}
    rounded = {"payments": {"2026-04": [{"amount": 24000.0, "due_day": 25}, {"amount": 18250.0, "due_day": 25},
                                         {"amount": 64000.0, "due_day": 25}]}}
    assert [f["list"] for f in scan.mirrored_records(rounded, real)] == ["payments.2026-04"]
