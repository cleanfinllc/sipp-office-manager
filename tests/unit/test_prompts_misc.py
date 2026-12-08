"""Prompts migrated out of the bank-downloader OCR, file-renamer and
lender-packager scripts into ``config/prompts``.

Pinned here, per call site: the LLM receives a :class:`RenderedPrompt` carrying
the expected ``prompt_id`` for BOTH the system instruction and the user
framing, so the text sent is the reviewed file and nothing assembled in Python.
And each prompt renders with realistic values, keeping the wording the older
in-code tests asserted on (they read the Python source, which no longer holds
the prompt).
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from core import prompts
from core.prompts import RenderedPrompt

ROOT = Path(__file__).resolve().parents[2]


def _load(rel: str, name: str):
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ocr():
    return _load("modules/bank-downloader/scripts/ocr-statement-names.py",
                 "_ocr_statements_prompts")


@pytest.fixture(scope="module")
def rw():
    return _load("modules/file-renamer/rename-workflow.py", "_rename_workflow_prompts")


@pytest.fixture(scope="module")
def pack():
    return _load("modules/lender-packager/scripts/run_lender_packager.py",
                 "_lender_packager_prompts")


def _capture(monkeypatch, name, reply):
    import core.gemini_helper as gh
    seen = {}

    def fake(system, user, *args, **kwargs):
        seen["system"], seen["user"] = system, user
        return reply

    monkeypatch.setattr(gh, name, fake)
    return seen


def _assert_prompt(text, prompt_id):
    assert isinstance(text, RenderedPrompt), f"{prompt_id}: sent a plain str"
    assert text.prompt_id == prompt_id
    assert text.sha256 == prompts.sha256_text(str(text))


# ── bank-downloader: ocr-statement-names.py ──────────────────────────────────

def test_bank_ocr_sends_the_tracked_prompts(ocr, monkeypatch, tmp_path):
    seen = _capture(monkeypatch, "call_gemini_with_documents", {"confidence": 0.9})
    pdf = tmp_path / "s.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    name = "Checking x1234 {{ not_a_slot }}.pdf"
    ocr.ocr_one(pdf, {"path": f"Stmts/{name}", "folder": "Stmts", "name": name})
    _assert_prompt(seen["system"], "bank_statement_ocr_system")
    _assert_prompt(seen["user"], "bank_statement_ocr_user")
    assert seen["system"] == ocr.SYSTEM_PROMPT
    # The filename is a value: its braces reach the model literally.
    assert seen["user"].startswith(f"Document filename: {name}\nThis is a bank statement.")


def test_bank_ocr_prompt_keeps_its_contract():
    text = prompts.render("bank_statement_ocr_system")
    assert text.endswith("Never paraphrase.\n")
    for key in ("declared_account", "account_holder", "period_start", "period_end",
                "quotes", "confidence"):
        assert f'"{key}"' in text
    assert "is NOT the account" in text and "is NOT the holder" in text
    assert "Return null rather than a guess" in text


def _configured_account_numbers() -> set[str]:
    found: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and re.search(r"acc(oun)?t", k, re.I):
                    found.update(d for d in re.findall(r"\d{4,}", v))
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for path in (ROOT / "config" / "local").rglob("*.json"):
        try:
            walk(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return found


def test_bank_ocr_examples_are_not_real_account_numbers():
    """The format examples once quoted three of this tenant's real accounts.
    Derived from config/local, so it skips on a clean checkout."""
    accounts = _configured_account_numbers()
    if not accounts:
        pytest.skip("no config/local account numbers to compare against")
    body = prompts.load("bank_statement_ocr_system").body
    digits = set(re.findall(r"\d{4,}", body))
    leaked = {d for d in digits for a in accounts if a.endswith(d) or d.endswith(a)}
    assert not leaked, f"bank OCR prompt quotes configured account numbers: {sorted(leaked)}"


# ── file-renamer: rename-workflow.py ─────────────────────────────────────────

def test_renamer_fallback_sends_the_tracked_prompts(rw, monkeypatch):
    seen = _capture(monkeypatch, "call_gemini_with_images", {"doc_type": "1099"})
    monkeypatch.setattr(rw, "_pdf_pages_as_images", lambda path, **kw: ["aW1n"])
    assert rw._gemini_extract_fields("x.pdf") == {"doc_type": "1099"}
    _assert_prompt(seen["system"], "renamer_label_system")
    _assert_prompt(seen["user"], "renamer_label_user")
    assert seen["user"] == "Extract the naming fields."
    # The vocabularies and the parent company come from config at run time.
    assert ", ".join(sorted(rw.DOC_TYPES)) in seen["system"]
    assert ", ".join(sorted(rw.ENTITIES)) in seen["system"]
    assert ", ".join(sorted(rw.BILLING_PARTIES)) in seen["system"]
    assert f"return '{rw.PARENT_ENTITY}'." in seen["system"]


def _renamer_prompt(**overrides):
    values = dict(known_parties="AcmeLeasing, PanelPolishers",
                  known_types="1099, LeaseInvoice, PaymentInvoice",
                  known_entities="ExampleSolarOne, ExampleSolarTwo",
                  parent_entity="ExampleParent")
    values.update(overrides)
    return prompts.render("renamer_label_system", **values)


def test_renamer_prompt_names_no_sanitized_placeholder():
    """The scrub's placeholder once survived in this prompt and the model
    returned it as an entity; the parent fallback is a variable from config."""
    body = prompts.load("renamer_label_system").body
    for bad in ("YourCompany", "Your Company", "CHANGE_ME", "ENTITY1"):
        assert bad not in body
    assert "parent_entity" in prompts.load("renamer_label_system").variables
    assert "return 'ExampleParent'." in _renamer_prompt()


def test_renamer_prompt_asks_for_a_matchable_biller_spelling():
    text = _renamer_prompt()
    biller = text[text.index("billing_party: the company"):text.index("- doc_type")]
    assert "no spaces" not in biller
    assert "AS PRINTED" in biller


def test_renamer_prompt_says_which_date_it_wants():
    text = _renamer_prompt()
    assert "NOT the due date" in text and "performed" in text
    assert text.endswith("Return strictly JSON, no prose.")


# ── lender-packager: run_lender_packager.py ──────────────────────────────────

def _report(**extra):
    report = {
        "dscr": [{}, {}, {}],
        "dscr_compliance": [{"status": "PASS"}, {"status": "FAIL"}],
        "pnl": [{}] * 12, "sites": [{}] * 8, "reserves": [{}], "storage": [],
        "performance_12mo": {"portfolio": {"expected_kwh": 1234567,
                                           "actual_kwh": 1200000,
                                           "variance_pct": -2.8}},
        "guarantees": [],
    }
    report.update(extra)
    return report


def test_lender_narrative_sends_the_tracked_prompts(pack, monkeypatch):
    seen = _capture(monkeypatch, "call_gemini_text", "narrative")
    assert pack.generate_narrative(_report(), "2026-10", "portfolio") == "narrative"
    _assert_prompt(seen["system"], "lender_narrative_system")
    _assert_prompt(seen["user"], "lender_narrative_user")
    user = seen["user"]
    assert user.startswith("Generate a brief executive narrative for a portfolio-scope "
                           "lender compliance report for period 2026-10.\n\n")
    assert ("- DSCR results: 3 monthly results recorded; binding covenant status "
            "per entity: 1 fail, 1 pass (1 passing)\n") in user
    assert ("- System performance (trailing 12 months): expected 1,234,567 kWh vs "
            "actual 1,200,000 kWh (-2.8% variance)\n") in user
    assert "- Sites: 8\n" in user and "- Reserve accounts tracked: 1\n" in user


def test_lender_status_phrases_are_prompt_wording(pack, monkeypatch):
    seen = _capture(monkeypatch, "call_gemini_text", "n")
    pack.generate_narrative(
        _report(dscr=[], dscr_compliance=[],
                unavailable={"guarantees": "om_db down", "performance": "x"}),
        "2026-Q3", "spv")
    user = seen["user"]
    _assert_prompt(user, "lender_narrative_user")
    assert ("- DSCR results: NOT YET RECORDED — debt instruments/DSCR runs pending "
            "data onboarding; do NOT describe this as covenant failure\n") in user
    assert ("- System performance (trailing 12 months): UNAVAILABLE — section "
            "failed; say so\n") in user
    assert ("- PPA production guarantees: UNAVAILABLE — section failed (om_db down); "
            "say so, do not say none are configured\n") in user


def test_lender_prompt_renders_the_no_baseline_branch():
    text = prompts.render(
        "lender_narrative_user", scope="spv", period="2026-09", site_count=1,
        dscr_count=1, dscr_breakdown="", dscr_pass=0,
        performance_unavailable=False, has_baseline=False, expected_kwh="",
        actual_kwh="", variance_pct="", guarantees_unavailable=False,
        guarantees_error="", guarantee_summary="none configured", pnl_rows=0,
        reserve_count=0, storage_count=0)
    assert "per entity: none (0 passing)" in text
    assert "(trailing 12 months): no baseline available\n" in text
    assert "- PPA production guarantees: none configured\n" in text
    assert text.endswith("DSCR status, and risk factors.")
