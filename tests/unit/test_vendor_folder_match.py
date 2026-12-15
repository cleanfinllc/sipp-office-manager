"""Unit tests for inbox vendor-folder matching.

The Inbox vendor folders are a curated, deduplicated set. Filing previously took
whatever name the extractor produced and called store.makedirs() on it, so
"Heliodyne", "Heliodyne Inc" and "HELIODYNE" each created their own folder. Matching
must resolve to an EXISTING folder or fall back to _Review — never mint a new one.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "modules" / "ap-checker" / "scripts"))

from _common import (  # noqa: E402
    REVIEW_FOLDER,
    list_vendor_folders,
    match_vendor_folder,
    normalize_vendor_key,
)

FOLDERS = [
    "Acme Pest (pest control)", "Summit Solar", "Clearview Solar Inc",
    "Sam Rivera", "Baker & Lowe", "Pine Hollow Cleaning - Panel Polishers",
    "Pine Hollow Mowing - Pat Morgan", "Heliodyne", "Northwind Accounting", "Stem",
]


class _Store:
    """Minimal storage stub exposing just list_folders."""

    def __init__(self, names, boom=False):
        self._names = names
        self._boom = boom
        self.calls = 0

    def list_folders(self, path):
        self.calls += 1
        if self._boom:
            raise RuntimeError("drive unavailable")
        return [{"name": n} for n in self._names]


@pytest.fixture()
def no_gemini(monkeypatch):
    """Fail the test if Gemini is consulted — deterministic paths must not call it."""
    def _boom(*a, **k):
        pytest.fail("Gemini called for a case that should resolve deterministically")
    monkeypatch.setattr("core.gemini_helper.call_gemini_json", _boom)


def _gemini(monkeypatch, payload):
    monkeypatch.setattr("core.gemini_helper.call_gemini_json", lambda *a, **k: payload)


# ── normalization ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("Heliodyne Inc", "heliodyne"),
    ("HELIODYNE", "heliodyne"),
    ("Summit Solar, Inc.", "summit solar"),
    ("Acme Pest (pest control)", "acme pest"),
    ("Clearview Solar Inc", "clearview solar"),
    ("  Stem   LLC ", "stem"),
    ("", ""),
])
def test_normalize_vendor_key(raw, expected):
    assert normalize_vendor_key(raw) == expected


# ── deterministic matching (no LLM) ─────────────────────────────────────────

@pytest.mark.parametrize("vendor,expected", [
    ("Heliodyne Inc", "Heliodyne"),
    ("HELIODYNE", "Heliodyne"),
    ("Summit Solar, Inc.", "Summit Solar"),
    ("Acme Pest", "Acme Pest (pest control)"),
    ("Sam Rivera", "Sam Rivera"),
])
def test_exact_match_skips_gemini(vendor, expected, no_gemini):
    folder, conf, _ = match_vendor_folder(None, "Invoices/Inbox", vendor, folders=FOLDERS)
    assert folder == expected
    assert conf == 1.0


# ── LLM-assisted matching ───────────────────────────────────────────────────

def test_gemini_choice_is_accepted(monkeypatch):
    _gemini(monkeypatch, {"folder": "Baker & Lowe", "confidence": 0.95, "reason": "ampersand"})
    folder, conf, _ = match_vendor_folder(None, "x", "Baker and Lowe", folders=FOLDERS)
    assert folder == "Baker & Lowe"
    assert conf == 0.95


def test_low_confidence_goes_to_review(monkeypatch):
    _gemini(monkeypatch, {"folder": "Stem", "confidence": 0.4, "reason": "weak"})
    folder, _, _ = match_vendor_folder(None, "x", "Some Other Co", folders=FOLDERS)
    assert folder == REVIEW_FOLDER


def test_null_choice_goes_to_review(monkeypatch):
    _gemini(monkeypatch, {"folder": None, "confidence": 0.0, "reason": "unknown"})
    folder, _, _ = match_vendor_folder(None, "x", "Totally Unknown LLC", folders=FOLDERS)
    assert folder == REVIEW_FOLDER


def test_invented_folder_is_rejected(monkeypatch):
    """A hallucinated folder name must never become a filing target."""
    _gemini(monkeypatch, {"folder": "Heliodyne Solar Services", "confidence": 0.99, "reason": "made up"})
    folder, conf, reason = match_vendor_folder(None, "x", "Heliodyne Solar Services", folders=FOLDERS)
    assert folder == REVIEW_FOLDER
    assert conf == 0.0
    assert "unknown folder" in reason


def test_invented_folder_recovered_when_only_formatting_differs(monkeypatch):
    """'Heliodyne, Inc.' normalizes onto the real 'Heliodyne' folder rather than _Review."""
    _gemini(monkeypatch, {"folder": "Heliodyne, Inc.", "confidence": 0.9, "reason": "suffix"})
    folder, _, _ = match_vendor_folder(None, "x", "Heliodyne Billing Dept", folders=FOLDERS)
    assert folder == "Heliodyne"


def test_gemini_failure_falls_back_to_review(monkeypatch):
    _gemini(monkeypatch, None)
    folder, _, _ = match_vendor_folder(None, "x", "Unmatchable", folders=FOLDERS)
    assert folder == REVIEW_FOLDER


def test_threshold_is_configurable(monkeypatch):
    _gemini(monkeypatch, {"folder": "Stem", "confidence": 0.6, "reason": "ok"})
    assert match_vendor_folder(None, "x", "Stem Energy", folders=FOLDERS,
                               min_confidence=0.5)[0] == "Stem"
    assert match_vendor_folder(None, "x", "Stem Energy", folders=FOLDERS,
                               min_confidence=0.9)[0] == REVIEW_FOLDER


# ── folder listing ──────────────────────────────────────────────────────────

def test_control_folders_are_excluded():
    store = _Store(FOLDERS + ["_Review", "_Trash"])
    assert "_Review" not in list_vendor_folders(store, "Invoices/Inbox")
    assert "_Trash" not in list_vendor_folders(store, "Invoices/Inbox")


def test_listing_failure_is_not_fatal():
    assert list_vendor_folders(_Store([], boom=True), "Invoices/Inbox") == []


def test_no_folders_means_review(no_gemini):
    folder, conf, _ = match_vendor_folder(_Store([]), "Invoices/Inbox", "Heliodyne")
    assert folder == REVIEW_FOLDER
    assert conf == 0.0


def test_prefetched_folders_avoid_relisting(no_gemini):
    """Batch callers pass the list once instead of hitting Drive per invoice."""
    store = _Store(FOLDERS)
    match_vendor_folder(store, "Invoices/Inbox", "Heliodyne Inc", folders=FOLDERS)
    assert store.calls == 0
