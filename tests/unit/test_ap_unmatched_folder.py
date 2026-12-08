"""E3 — unmatched-vendor invoices get their own folder, not `_Review`.

Step 1 sent unmatched-vendor INVOICES (status `fetched`) and non-invoice
DOCUMENTS (status `review`) to the same `_Review` folder. The Part C guard stops
Trash All from deleting a live row's PDF, but the folder still mixes "please
pay" with "please ignore" and the UI shows Parse and Promote buttons side by
side in one list.

Existing production files are NOT moved — the migration is the user's call.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

HTML = (ROOT / "dashboard" / "templates" / "dashboard.html").read_text()


class _Store:
    def __init__(self):
        self.dirs = []
        self.writes = {}

    def makedirs(self, path):
        self.dirs.append(path)

    def exists(self, path):
        return path in self.writes

    def write_bytes(self, path, data):
        self.writes[path] = data


def test_match_vendor_folder_honours_the_fallback(monkeypatch):
    import _common
    monkeypatch.setattr("core.gemini_helper.call_gemini_json", lambda *a, **k: {})
    folder, _conf, _reason = _common.match_vendor_folder(
        object(), "Invoices/Inbox", "Mystery Vendor",
        folders=["Known Vendor"], fallback="_Unmatched")
    assert folder == "_Unmatched", (
        "the fallback must be a parameter: a non-invoice and an unmatched "
        "invoice can no longer share one folder"
    )


def test_match_vendor_folder_still_defaults_to_review(monkeypatch):
    import _common
    monkeypatch.setattr("core.gemini_helper.call_gemini_json", lambda *a, **k: {})
    folder, _conf, _reason = _common.match_vendor_folder(
        object(), "Invoices/Inbox", "Mystery Vendor", folders=["Known Vendor"])
    assert folder == "_Review"


def test_an_unmatched_invoice_is_saved_under_unmatched(monkeypatch):
    import _common
    import step1_fetch
    monkeypatch.setattr(_common, "match_vendor_folder",
                        lambda *a, **k: ("_Unmatched", 0.0, "no confident folder match"))
    store = _Store()
    dest = step1_fetch.save_invoice_to_inbox(
        store, "Invoices/Inbox", "Mystery Vendor", "inv.pdf", b"%PDF", False,
        fallback_folder="_Unmatched")
    assert dest == "Invoices/Inbox/_Unmatched/inv.pdf"
    assert store.writes == {"Invoices/Inbox/_Unmatched/inv.pdf": b"%PDF"}


def test_step1_passes_the_configured_unmatched_folder_for_invoices():
    src = (SCRIPTS / "step1_fetch.py").read_text()
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import _common
    assert _common.UNMATCHED_FOLDER == "_Unmatched"
    assert '"unmatched_folder", UNMATCHED_FOLDER' in src, (
        "the folder must come from ap-config.json paths.unmatched_folder with a "
        "_Unmatched default"
    )
    assert "fallback_folder=unmatched_folder" in src, (
        "the INVOICE call site must pass it; the non-invoice path keeps _Review"
    )


def test_triage_renders_unmatched_as_its_own_section_without_trash_all():
    assert "Invoices — vendor not recognised" in HTML
    assert "if (folder !== '_Unmatched')" in HTML, (
        "_Unmatched files belong to live rows — no Trash All there"
    )
