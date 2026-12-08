"""No tracked file names this tenant or quotes one of its account numbers.

The previous guard was one gitleaks regex of three literals, so the tree
"passed" while 154 tracked files named the tenant's LLCs, sites, vendors,
customers and staff (2026-11-12). This one derives what to look for from
config/local (tests/support/tenant_terms.py): every LLC, site, vendor,
customer and contact configured here, the tenant's own domains, and its full
account numbers. It therefore runs wherever tenant config exists and SKIPS on
a clean clone — the public repository cannot hold the list without becoming
the leak.

Real names belong in config/local. Code reads them from config; tests, docs
and comments use the synthetic names (Pine Hollow, Fairhaven, Heliodyne ...).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.support.tenant_terms import (
    account_numbers, find_account_numbers, find_terms, tenant_terms)

ROOT = Path(__file__).resolve().parents[2]


def _tracked_text_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True,
                         check=True).stdout.decode().split("\0")
    files = []
    for rel in out:
        if not rel or rel.startswith("config/local/"):
            continue
        path = ROOT / rel
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\0" in raw[:4096]:
            continue
        files.append(path)
    return files


@pytest.fixture(scope="module")
def tracked():
    if not tenant_terms():
        pytest.skip("no config/local tier — nothing tenant-specific to look for")
    return {p: p.read_text(encoding="utf-8", errors="replace") for p in _tracked_text_files()}


def test_no_tracked_file_names_this_tenant(tracked):
    hits = {}
    for path, text in tracked.items():
        found = find_terms(text)
        if found:
            hits[path.relative_to(ROOT).as_posix()] = sorted(found)[:6]
    assert not hits, (
        "tracked files name this tenant (real names belong in config/local; use "
        f"the synthetic names in tests/docs): {hits}")


def test_no_tracked_file_quotes_a_configured_account_number(tracked):
    if not account_numbers():
        pytest.skip("no account numbers configured")
    hits = sorted(path.relative_to(ROOT).as_posix() for path, text in tracked.items()
                  if find_account_numbers(text))
    assert not hits, f"tracked files quote a real account number: {hits}"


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
