"""file_renamer: no Unknown_* renames, no X_1 <-> X_2 flip-flop, exit 2 when
a file cannot be identified.  WS7 item 8."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules/file-renamer/rename-workflow.py"


@pytest.fixture(scope="module")
def rw():
    spec = importlib.util.spec_from_file_location("rename_workflow_edges", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeStore:
    def __init__(self, existing=(), tmp=None):
        self.existing = set(existing)
        self.tmp = tmp
        self.written, self.deleted = [], []

    def download_to_temp(self, path):
        self.tmp.write_bytes(b"%PDF-1.4 fake")
        return self.tmp

    def exists(self, path):
        return path in self.existing

    def write_bytes(self, path, data):
        self.written.append(path)
        self.existing.add(path)

    def delete(self, path):
        self.deleted.append(path)


def _fields(rw, monkeypatch, *, text="", gemini=None):
    monkeypatch.setattr(rw, "extract_text", lambda p: text)
    monkeypatch.setattr(rw, "_gemini_extract_fields", lambda p: gemini)


def test_empty_ocr_and_no_gemini_is_unresolved_and_not_renamed(rw, monkeypatch, tmp_path):
    _fields(rw, monkeypatch, text="", gemini=None)
    store = FakeStore(tmp=tmp_path / "t.pdf")
    r = rw.process_file(store, "Staging", {"path": "Staging/scan0001.pdf", "name": "scan0001.pdf"})
    assert r["status"] == "unresolved"
    assert r["renamed"] == "scan0001.pdf"
    assert store.written == [] and store.deleted == []


def test_unresolved_makes_the_run_exit_2_and_prints_the_note(rw, capsys):
    code = rw.exit_code_for([{"status": "renamed", "original": "a.pdf"},
                             {"status": "unresolved", "original": "scan0001.pdf"}])
    out = capsys.readouterr().out
    assert code == 2 and "scan0001.pdf" in out and "Exit codes:" in out


def test_clean_run_exits_0(rw):
    assert rw.exit_code_for([{"status": "renamed", "original": "a.pdf"},
                             {"status": "already correct", "original": "b.pdf"}]) == 0


@pytest.mark.parametrize("orig", [
    "BillA_Invoice_EntityX_NA_March_2026.pdf",
    "BillA_Invoice_EntityX_NA_March_2026_1.pdf",
    "BillA_Invoice_EntityX_NA_March_2026_17.pdf",
])
def test_collision_suffixed_name_is_already_correct(rw, orig):
    assert rw._is_already_named(orig, "BillA_Invoice_EntityX_NA_March_2026.pdf")


@pytest.mark.parametrize("orig", [
    "scan.pdf",
    "BillA_Invoice_EntityX_NA_March_2026_final.pdf",
    "BillA_Invoice_EntityY_NA_March_2026_1.pdf",
])
def test_other_names_are_not(rw, orig):
    assert not rw._is_already_named(orig, "BillA_Invoice_EntityX_NA_March_2026.pdf")


def test_x_1_is_left_alone_not_flipped_to_x_2(rw, monkeypatch, tmp_path):
    """The loop: X_1.pdf != X.pdf, unique_name finds X_1 (itself) -> X_2, then back."""
    _fields(rw, monkeypatch, text="")
    monkeypatch.setattr(rw, "detect_billing_party", lambda t: "BillA")
    monkeypatch.setattr(rw, "detect_entity", lambda t: "EntityX")
    monkeypatch.setattr(rw, "detect_type", lambda t: "Invoice")
    monkeypatch.setattr(rw, "detect_account", lambda t: "NA")
    monkeypatch.setattr(rw, "detect_month_year", lambda t, d: ("March", "2026"))
    name = "BillA_Invoice_EntityX_NA_March_2026_1.pdf"
    store = FakeStore(existing={f"Staging/{name}", "Staging/BillA_Invoice_EntityX_NA_March_2026.pdf"},
                      tmp=tmp_path / "t.pdf")
    r = rw.process_file(store, "Staging", {"path": f"Staging/{name}", "name": name})
    assert r["status"] == "already correct" and r["renamed"] == name
    assert store.written == [] and store.deleted == []


def test_partially_known_document_is_still_renamed(rw, monkeypatch, tmp_path):
    _fields(rw, monkeypatch, text="")
    monkeypatch.setattr(rw, "detect_billing_party", lambda t: "BillA")
    monkeypatch.setattr(rw, "detect_entity", lambda t: "Unknown")
    monkeypatch.setattr(rw, "detect_type", lambda t: "Invoice")
    monkeypatch.setattr(rw, "detect_account", lambda t: "NA")
    monkeypatch.setattr(rw, "detect_month_year", lambda t, d: ("Unknown", "Unknown"))
    store = FakeStore(tmp=tmp_path / "t.pdf")
    r = rw.process_file(store, "Staging", {"path": "Staging/x.pdf", "name": "x.pdf"})
    assert r["status"] == "renamed"
