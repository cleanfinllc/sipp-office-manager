"""The project is MIT-licensed, and the dashboard says so.

Pins three things that drift apart silently:

* ``LICENSE`` is the MIT text, held by CleanFin LLC;
* the dashboard's licence dialog quotes that SAME text — a copy in a template
  is the kind of thing that is edited in one place and not the other;
* ``THIRD_PARTY_NOTICES.md`` names every production module that imports
  PyMuPDF (AGPL-3.0). The list is DERIVED from the source, so a new caller
  that is not disclosed fails here instead of shipping undisclosed.
"""
from __future__ import annotations

import html
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LICENSE = (ROOT / "LICENSE").read_text(encoding="utf-8")
TEMPLATE = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text(encoding="utf-8")
NOTICES = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")

_FITZ_IMPORT = re.compile(r"^\s*(import fitz|from fitz |import pymupdf|from pymupdf )", re.M)


def _norm(text: str) -> str:
    return " ".join(text.split())


def test_license_is_mit_held_by_cleanfin():
    assert LICENSE.startswith("MIT License\n")
    assert "Copyright (c) 2026 CleanFin LLC" in LICENSE
    assert "THE SOFTWARE IS PROVIDED \"AS IS\"" in LICENSE


def test_dashboard_dialog_quotes_the_license_file_verbatim():
    m = re.search(r'<dialog id="license-modal".*?<pre>(.*?)</pre>', TEMPLATE, re.S)
    assert m, "the dashboard has no licence dialog"
    body = LICENSE.split("\n", 2)[2]          # drop the "MIT License" title line
    assert _norm(html.unescape(m.group(1))) == _norm(body)


def test_footer_carries_attribution_and_opens_the_dialog():
    m = re.search(r'<footer id="sipp-colophon">(.*?)</footer>', TEMPLATE, re.S)
    assert m, "the dashboard has no colophon footer"
    footer = m.group(1)
    assert "An AI agent by <strong>CleanFin LLC</strong>" in footer
    assert "MIT License" in footer
    assert 'onclick="openLicenseModal()"' in footer
    assert "function openLicenseModal()" in TEMPLATE


def test_every_pymupdf_caller_is_disclosed():
    tracked = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, check=True,
                             capture_output=True, text=True).stdout.split()
    callers = sorted(
        p for p in tracked
        if not p.startswith("tests/") and "/tests/" not in p
        and _FITZ_IMPORT.search((ROOT / p).read_text(encoding="utf-8", errors="replace"))
    )
    assert callers, "derivation found no PyMuPDF caller — the regex is stale"
    missing = [p for p in callers if f"`{p}`" not in NOTICES]
    assert not missing, f"PyMuPDF (AGPL-3.0) callers not in THIRD_PARTY_NOTICES.md: {missing}"


def test_readme_states_the_license():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "[MIT License](LICENSE)" in readme
    assert "THIRD_PARTY_NOTICES.md" in readme
