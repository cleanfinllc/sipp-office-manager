"""No tracked file names this tenant, locates its sites or quotes its figures.

The previous guard was one gitleaks regex of three literals, so the tree
"passed" while 154 tracked files named the tenant's LLCs, sites, vendors,
customers and staff (2026-11-12). This one derives what to look for from
config/local (tests/support/tenant_terms.py): every LLC, site, vendor,
customer and contact configured here, the tenant's own domains, and its full
account numbers. It therefore runs wherever tenant config exists and SKIPS on
a clean clone — the public repository cannot hold the list without becoming
the leak.

A review of the first public tree (2026-12-14) found what a NAME scan over
TEXT files could not see, and each has its own check below:

* three real site names inside PDF fixtures — a compressed document holds no
  searchable name, and several were being read "as text" because their first
  4 KB happened to hold no NUL byte. Documents are now text-extracted, and a
  binary that cannot be read (an image) must be pinned as reviewed;
* thirteen real site locations, each moved by the same offset;
* real account endings (four digits; the account rule wanted six);
* a real balance written ``12_345.67`` while the private list said "12,345.67";
* a vendor's everyday two-word name, where config holds the long legal one.

Real names belong in config/local. Code reads them from config; tests, docs
and comments use the synthetic names (Pine Hollow, Fairhaven, Heliodyne ...)
and INVENTED numbers — a real value with the name changed is still the value.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from tests.support import tenant_terms as scan
from tests.support.tenant_terms import (
    account_numbers, find_account_numbers, find_terms, tenant_terms)

ROOT = Path(__file__).resolve().parents[2]
REVIEWED = ROOT / "tests" / "support" / "reviewed_binaries.json"


def _tracked() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True,
                         check=True).stdout.decode().split("\0")
    return [ROOT / rel for rel in out
            if rel and not rel.startswith("config/local/") and (ROOT / rel).is_file()]


def _readable(path: Path) -> str | None:
    """The file's text, or None for a binary this scan cannot read."""
    if path.suffix.lower() in scan.DOCUMENT_SUFFIXES:
        return scan.document_text(path)
    raw = path.read_bytes()
    if b"\0" in raw[:4096]:
        return None
    return raw.decode("utf-8", errors="replace")


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


# ── runs everywhere, a clean clone included ──────────────────────────────────

def test_every_unreadable_binary_was_looked_at():
    """An image can show a site, an invoice or a screenshot of real data, and
    no text scan will ever know. Each one is pinned by hash after a person has
    opened it; a new or changed one fails here until that is done."""
    reviewed = json.loads(REVIEWED.read_text(encoding="utf-8"))["files"]
    unread = {}
    for path in _tracked():
        if path.suffix.lower() in scan.DOCUMENT_SUFFIXES:
            continue
        raw = path.read_bytes()
        if b"\0" in raw[:4096]:
            unread[_rel(path)] = hashlib.sha256(raw).hexdigest()
    changed = sorted(p for p, digest in unread.items() if reviewed.get(p) != digest)
    assert not changed, (
        "binary files nobody has reviewed for tenant data (open each one, then "
        f"record its sha256 in {REVIEWED.relative_to(ROOT)}): {changed}")
    stale = sorted(set(reviewed) - set(unread))
    assert not stale, f"reviewed_binaries.json lists files that are no longer tracked binaries: {stale}"


def test_every_tracked_document_can_be_read():
    """A PDF or Office file that cannot be opened has not been checked."""
    for path in _tracked():
        if path.suffix.lower() in scan.DOCUMENT_SUFFIXES:
            assert scan.document_text(path).strip(), f"{_rel(path)}: no text could be extracted"


# ── needs config/local: there is nothing to look for without it ──────────────

@pytest.fixture(scope="module")
def tracked():
    if not tenant_terms():
        pytest.skip("no config/local tier — nothing tenant-specific to look for")
    out = {}
    for path in _tracked():
        text = _readable(path)
        if text is not None:
            out[path] = text
    return out


def test_no_tracked_file_names_this_tenant(tracked):
    hits = {}
    for path, text in tracked.items():
        found = find_terms(text)
        if found:
            hits[_rel(path)] = sorted(found)[:6]
    assert not hits, (
        "tracked files name this tenant (real names belong in config/local; use "
        f"the synthetic names in tests/docs): {hits}")


def test_no_tracked_file_quotes_a_configured_account_number(tracked):
    if not account_numbers():
        pytest.skip("no account numbers configured")
    hits = sorted(_rel(path) for path, text in tracked.items()
                  if find_account_numbers(text))
    assert not hits, f"tracked files quote a real account number: {hits}"


def test_no_tracked_file_uses_the_short_form_of_a_real_name(tracked):
    """"AB Electrical" for a vendor configured as "AB Electrical Services Inc",
    or a pseudonym that keeps the real name's distinctive short word."""
    if not scan.tenant_names():
        pytest.skip("no multi-word names configured")
    hits = {}
    for path, text in tracked.items():
        found = scan.find_short_phrases(text)
        if found:
            hits[_rel(path)] = sorted(" ".join(f.split()) for f in found)[:6]
    assert not hits, (
        "tracked files use a two-word piece of a real name (invent a name that "
        f"shares no word with it): {hits}")


def test_no_tracked_file_ends_an_account_with_real_digits(tracked):
    if not scan.account_suffixes():
        pytest.skip("no accounts configured")
    hits = {}
    for path, text in tracked.items():
        found = scan.find_account_suffixes(text)
        if found:
            hits[_rel(path)] = sorted(found)
    assert not hits, (
        "tracked files write a real account's last four digits (use an invented "
        f"suffix such as 7001): {hits}")


def test_no_tracked_file_quotes_a_real_figure(tracked):
    """A rent, a balance, a system size or a price from the deal config, in
    whatever digit grouping it was typed."""
    if not scan.tenant_figures():
        pytest.skip("no figures configured")
    hits = {}
    for path, text in tracked.items():
        if _rel(path).startswith("infra/azure/sdks/"):
            continue              # generated SDK: API constants, no prose
        found = scan.find_figures(text)
        if found:
            hits[_rel(path)] = sorted(found)[:6]
    assert not hits, (
        "tracked files quote a figure from the tenant's deal or asset config "
        f"(invent the number; do not adjust a real one): {hits}")


def test_no_tracked_file_locates_a_real_site(tracked):
    sites = scan.site_coordinates()
    if not sites:
        pytest.skip("no site coordinates configured")
    near, points = {}, set()
    for path, text in tracked.items():
        found = scan.coordinate_pairs(text)
        points |= found
        close = scan.near_a_site(found, sites)
        if close:
            near[_rel(path)] = len(close)
    assert not near, f"tracked files hold coordinates within ~5 km of a real site: {near}"
    shifted = scan.shifted_copies(points, sites)
    assert not shifted, (
        "tracked coordinates are real site locations moved by one constant offset "
        f"(the offset falls out of any two points; invent the layout): {shifted}")


def test_no_template_is_the_real_config_with_the_names_removed():
    """The example configs carried the real portfolio record for record under
    CHANGE_ME names, with each size and price rounded by a few percent."""
    pairs = scan.template_pairs()
    if not pairs:
        pytest.skip("no config/local tier")
    hits = {}
    for template, mine in pairs:
        try:
            found = scan.mirrored_records(json.loads(template.read_text(encoding="utf-8")),
                                          json.loads(mine.read_text(encoding="utf-8")))
        except ValueError:
            continue
        if found:
            hits[_rel(template)] = found
    assert not hits, (
        "a tracked template follows the tenant's own config record by record "
        f"(write a small invented example; do not round the real one): {hits}")


def test_the_derivation_is_not_vacuous():
    """A guard that derives nothing passes everything."""
    if not tenant_terms():
        pytest.skip("no config/local tier")
    assert len(tenant_terms()) > 20


def test_a_name_wrapped_across_lines_is_still_found():
    """A site name split over two comment lines passed the literal match and
    reached the public tree (2026-12-08)."""
    spaced = sorted(t for t in tenant_terms() if t.count(" ") == 1 and "@" not in t)
    if not spaced:
        pytest.skip("no two-word tenant term configured")
    first, second = spaced[0].split(" ")
    for wrapped in (f"{first}\n{second}", f"# see {first}\n# {second}'s report",
                    f"{first}\n    {second}", f" * {first}\n * {second}"):
        assert find_terms(wrapped), wrapped
    assert not find_terms(f"{first}. {second}")
