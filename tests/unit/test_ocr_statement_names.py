"""OCR statement naming (OPEN_WORK item 6 follow-up).

Tests the pure derivation + cross-check logic of ocr-statement-names.py with a
stubbed Gemini result — no network, no Drive, no credentials. The model only
READS; the filename is assembled deterministically and every disagreement is
flagged as AMBIGUOUS rather than renamed.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "bank-downloader" / "scripts" / "ocr-statement-names.py"


@pytest.fixture(scope="module")
def ocr():
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location("_ocr_statements", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_ocr_statements"] = mod
    spec.loader.exec_module(mod)
    return mod


def _raw(name="scan.pdf", folder="Stmts/x1333", declared="5550001333",
         holder="FAIRHAVEN SOLAR LLC", start="2026-02-02", end="2026-03-01",
         confidence=0.9):
    return {
        "file": f"{folder}/{name}", "folder": folder, "name": name,
        "method": "gemini-native-pdf (v1)", "size_bytes": 1000, "pages": 2,
        "declared_account": declared, "account_holder": holder,
        "period_start": start, "period_end": end,
        "quotes": {"account": "_", "holder": "_", "period": "_"},
        "confidence": confidence, "error": None,
    }


# ── F&M period rule: named by the START month, not the end ──────────────────

def test_fm_statement_uses_start_date_month(ocr):
    """F&M cycles end on the 1st of the NEXT month (2/02/26 thru 3/1/26), so the
    START date's month is the true statement month — the bug that shifted the
    whole archive one month (OPEN_WORK item 1) if end-date is used."""
    assert ocr._period_month("2026-02-02", "2026-03-01",
                             "FarmersMerchantsBank") == ("February", "2026")


def test_non_fm_statement_uses_end_date_month(ocr):
    """SunWest/NBKC statements are named by their END date."""
    assert ocr._period_month("2026-01-31", "2026-02-28",
                             "SunWestBank") == ("February", "2026")


def test_period_month_returns_none_when_no_dates(ocr):
    assert ocr._period_month(None, None, "SunWestBank") == (None, None)


# ── Holder label is a configured-name match, never a free-text grab ─────────

def test_holder_label_resolves_to_configured_entity(ocr, monkeypatch):
    class Ent:
        @staticmethod
        def known():
            return [("Fairhaven Solar LLC", "FairhavenSolar"),
                    ("Parent Holdings LLC", "ParentHoldings")]
    monkeypatch.setattr(ocr._mig._ren, "_known_entities", Ent.known)
    assert ocr.resolve_holder_label("FAIRHAVEN SOLAR LLC") == "FairhavenSolar"
    assert ocr.resolve_holder_label("Some uncapitalised text") is None


def test_folder_account_token_and_filename_tokens(ocr):
    assert ocr._folder_account_token("Stmts/x1333 - Bank Control Account") == "1333"
    assert ocr._folder_account_token("Stmts/no account here") is None
    toks = ocr._filename_account_tokens("united_XXXXXX4876_2024.pdf")
    assert toks == {"4876"}


# ── build_ocr_record: deterministic mapping + 4 cross-checks ────────────────

@pytest.fixture
def deterministic(ocr, monkeypatch):
    """Pin the shared resolver + holder resolver to stable values."""
    monkeypatch.setattr(ocr, "account_from_declaration",
                        lambda t: ("FMBank", "FairhavenSolar", "5550001333",
                                   "Stmts/x1333"))
    monkeypatch.setattr(ocr, "resolve_holder_label",
                        lambda h: "FairhavenSolar" if h else None)


def test_clean_extraction_proposes_rename(deterministic, ocr):
    rec = ocr.build_ocr_record(_raw(), frozenset())
    assert rec["status"] == "RENAME"
    assert rec["canonical"] == ("FMBank_BankStatement_FairhavenSolar_5550001333_"
                                "February_2026.pdf")
    assert "3285" not in rec["canonical"]


def test_already_canonical_is_ok(deterministic, ocr):
    raw = _raw(name="FMBank_BankStatement_FairhavenSolar_5550001333_February_2026.pdf")
    rec = ocr.build_ocr_record(raw, frozenset())
    assert rec["status"] == "OK"


def test_low_confidence_is_ambiguous(deterministic, ocr):
    raw = _raw(confidence=0.3)
    rec = ocr.build_ocr_record(raw, frozenset())
    assert rec["status"] == "AMBIGUOUS"
    assert "confidence" in rec["reason"]


def test_missing_account_is_unparseable(ocr, monkeypatch):
    monkeypatch.setattr(ocr, "account_from_declaration",
                        lambda t: (None, None, None, None))
    monkeypatch.setattr(ocr, "resolve_holder_label", lambda h: None)
    raw = _raw(declared=None)
    rec = ocr.build_ocr_record(raw, frozenset())
    assert rec["status"] == "UNPARSEABLE"
    assert "account" in rec["reason"]


def test_holder_vs_configured_entity_disagreement_is_ambiguous(ocr, monkeypatch):
    monkeypatch.setattr(ocr, "account_from_declaration",
                        lambda t: ("SWB", "MaplewoodAveSolar", "XXXXXX3285",
                                   "Stmts/x3285"))
    monkeypatch.setattr(ocr, "resolve_holder_label", lambda h: "LakesideSDSolar")
    rec = ocr.build_ocr_record(_raw(folder="Stmts/x3285",
                                    declared="XXXXXX3285",
                                    holder="LAKESIDE SD SOLAR LLC"), frozenset())
    assert rec["status"] == "AMBIGUOUS"
    assert "configured to 'MaplewoodAveSolar'" in rec["reason"]


def test_folder_vs_declared_account_is_ambiguous(deterministic, ocr):
    rec = ocr.build_ocr_record(_raw(folder="Stmts/x1111"), frozenset())
    assert rec["status"] == "AMBIGUOUS"
    assert "folder names account x1111" in rec["reason"]


def test_filename_contradicting_declared_account_is_ambiguous(deterministic, ocr):
    raw = _raw(name="united_XXXXXX4876_2024.pdf")
    rec = ocr.build_ocr_record(raw, frozenset())
    assert rec["status"] == "AMBIGUOUS"
    assert "4876" in rec["reason"] and "5550001333" in rec["reason"]


def test_case_collision_is_flagged_before_read(ocr):
    raw = _raw(name="SunwestBank_x.pdf")
    rec = ocr.build_ocr_record(raw, {"SunwestBank_x.pdf", "sunwestbank_x.pdf"})
    assert rec["status"] == "AMBIGUOUS"
    assert "capitalisation" in rec["reason"]


def test_gemini_error_is_unreadable(ocr):
    raw = _raw()
    raw["error"] = "ValueError: no response"
    rec = ocr.build_ocr_record(raw, frozenset())
    assert rec["status"] == "UNREADABLE"
    assert "no response" in rec["reason"]


# ── --limit budgets Gemini calls and never suppresses the report ────────────

def test_limit_counts_ocr_calls_and_still_writes_report(ocr, monkeypatch, tmp_path):
    """--limit N must budget Gemini CALLS, not records, and must still run the
    collision pass and write the --report JSON. The earlier version counted
    every record — so SKIPs for readable files exhausted the budget before a
    single OCR happened — and returned early, leaving a smoke run with no
    reviewable artifact."""
    import json
    import os
    import tempfile

    class Store:
        def list_files(self, folder, pattern):
            return [{"path": f"{folder}/f{i}.pdf", "name": f"f{i}.pdf",
                     "size": 1, "modified": "m"} for i in range(5)]

        def download_to_temp(self, path):
            fd, name = tempfile.mkstemp(suffix=".pdf")
            os.close(fd)
            return Path(name)

    monkeypatch.setattr(ocr._mig, "_get_store", lambda: Store())
    monkeypatch.setattr(ocr, "configured_folders", lambda: ["Stmts/A", "Stmts/B"])
    monkeypatch.setattr(ocr, "extract_text", lambda p: "")   # image-only → OCR path

    calls = []

    def fake_ocr(pdf_path, entry):
        calls.append(entry["name"])
        return {"file": entry["path"], "folder": entry["folder"],
                "name": entry["name"], "size_bytes": 10, "pages": 1,
                "method": "stub", "declared_account": None,
                "account_holder": None, "period_start": None,
                "period_end": None, "quotes": None, "confidence": None,
                "error": "stubbed"}

    monkeypatch.setattr(ocr, "ocr_one", fake_ocr)
    report = tmp_path / "proposal.json"
    monkeypatch.setattr(sys, "argv", ["ocr-statement-names.py",
                                      "--limit", "3", "--report", str(report)])
    assert ocr.main() == 0
    assert len(calls) == 3                       # the budget is OCR calls …
    data = json.loads(report.read_text())
    assert len(data["records"]) == 3             # … and the report still lands
    assert data["cost_proxy"]["calls"] == 3