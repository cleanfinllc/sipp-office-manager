"""AP intake, Asset Terms and covenant prompts are tracked config.

Each call site below used to build its instructions in Python. They now come
from ``config/prompts/{ap,terms,covenant}_*.md`` through ``core.prompts.render``,
so every request carries a :class:`RenderedPrompt` whose id and hash trace the
decision back to the reviewed text.

Two things are pinned:

* each call site SENDS a ``RenderedPrompt`` with the expected ``prompt_id``
  (the LLM is stubbed and the arguments captured) — a call site that quietly
  went back to an inline string would pass every content test and fail here;
* each prompt still carries the rules learned from production failures
  (CLAUDE.md: *AP Intake — the Biller Decides AR vs AP*, *Asset Terms
  Extraction*, *Covenant Extraction — Propose, Never Apply*).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from core import prompts
from core.prompts import RenderedPrompt

ROOT = Path(__file__).resolve().parents[2]
AP_SCRIPTS = ROOT / "modules" / "ap-checker" / "scripts"
sys.path.insert(0, str(AP_SCRIPTS))

HOSTILE = "{{ 7*7 }} {% if true %}x{% endif %} {# c #}"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Recorder:
    """Stands in for a call_gemini_* function and keeps every call."""

    def __init__(self, ret=None):
        self.calls: list[tuple] = []
        self.ret = ret

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.ret


def _sent_ids(rec: _Recorder, n_texts: int = 2) -> list[tuple]:
    out = []
    for args, _ in rec.calls:
        for text in args[:n_texts]:
            assert isinstance(text, RenderedPrompt), (
                f"call site sent a plain {type(text).__name__}, not a tracked prompt")
        out.append(tuple(t.prompt_id for t in args[:n_texts]))
    return out


# ── Call sites send tracked prompts ──────────────────────────────────────────

@pytest.fixture
def step1():
    import step1_fetch
    return step1_fetch


def test_step1_classifier_sends_tracked_prompts(step1, monkeypatch):
    rec = _Recorder({"classification": "invoice", "reason": "r"})
    monkeypatch.setattr(step1, "call_gemini_json", rec)
    monkeypatch.setattr(step1, "_our_entities",
                        lambda: ("Parent Co", "parent.example.com", ["Alpha Solar LLC"]))
    step1.llm_classify_with_rag("Invoice text", "ap@vendor.example.com", HOSTILE,
                                {"known_vendors": ["Acme"], "known_domains": ["acme.example.com"]})
    assert _sent_ids(rec) == [("ap_classify_system", "ap_classify_user")]
    system, user = rec.calls[0][0][:2]
    assert "Alpha Solar LLC" in system and "Parent Co" in system
    assert HOSTILE in user, "an untrusted subject must stay literal text"


def test_step2_extraction_sends_tracked_prompts(monkeypatch, tmp_path):
    import step2_parse
    rec = _Recorder({})
    monkeypatch.setattr(step2_parse, "call_gemini_json", rec)
    step2_parse.call_llm({"llcs": ["Alpha Solar LLC"]}, "Invoice " + HOSTILE)
    assert _sent_ids(rec) == [("ap_invoice_extract_system", "ap_invoice_extract")]
    user = rec.calls[0][0][1]
    assert "- Alpha Solar LLC" in user and HOSTILE in user

    import fitz
    pdf = tmp_path / "scan.pdf"
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "Invoice 1")
    doc.save(str(pdf))
    doc.close()
    vision = _Recorder(None)
    monkeypatch.setattr(step2_parse, "call_gemini_with_images", vision)
    step2_parse.call_llm_vision({"llcs": []}, str(pdf))
    assert _sent_ids(vision) == [("ap_invoice_extract_system", "ap_invoice_extract")]
    assert "[See attached invoice images]" in vision.calls[0][0][1]


def test_step4_folder_routing_sends_tracked_prompts(monkeypatch):
    import step4_file
    rec = _Recorder({"folder": None})
    monkeypatch.setattr(step4_file, "call_gemini_json", rec)
    step4_file.resolve_folder_with_llm("", None, ["Acme", "Beta"], {})
    assert _sent_ids(rec) == [("ap_folder_route_system", "ap_folder_route")]
    user = rec.calls[0][0][1]
    assert "(unknown)" in user and "(text could not be extracted)" in user
    assert "  - Acme\n  - Beta" in user


def test_common_vendor_id_and_folder_match_send_tracked_prompts(monkeypatch):
    import _common
    import core.gemini_helper as gh
    rec = _Recorder({"vendor": None, "folder": None})
    monkeypatch.setattr(gh, "call_gemini_json", rec)

    _common.identify_vendor_for_intake("Billing <b@acme.example.com>", HOSTILE,
                                       pdf_text="Acme invoice", vendor_map={"acme": {}})
    _common.match_vendor_folder(None, "Inbox", "Zeta Unmatched", subject="s",
                                pdf_text="p", folders=["Acme", "Beta"])
    assert _sent_ids(rec) == [("ap_vendor_id_system", "ap_vendor_id_user"),
                              ("ap_vendor_folder_match_system", "ap_vendor_folder_match_user")]
    vendor_user = rec.calls[0][0][1]
    assert HOSTILE in vendor_user and "Known vendors in this system:\n  - Acme" in vendor_user


def test_build_vendor_map_sends_tracked_prompts(monkeypatch):
    bvm = _load("build_vendor_map_under_test", AP_SCRIPTS / "build-vendor-map.py")
    rec = _Recorder({})
    monkeypatch.setattr(bvm, "call_gemini_json", rec)
    bvm._call_gemini_for_folder("OM - Site - Acme", "Acme", "", "Alpha Solar LLC")
    assert _sent_ids(rec) == [("ap_vendor_map_folder_system", "ap_vendor_map_folder")]
    assert '"function_category"' in rec.calls[0][0][1]


def test_terms_extract_and_reconcile_send_tracked_prompts(monkeypatch):
    import agents.terms_ingestion as ti
    import core.gemini_helper as gh
    docs, js = _Recorder({"fields": []}), _Recorder({"fields": []})
    monkeypatch.setattr(gh, "call_gemini_with_documents", docs)
    monkeypatch.setattr(gh, "call_gemini_json", js)
    monkeypatch.setattr(ti, "current_terms_for", lambda project_co: {})

    monkeypatch.setattr(ti, "to_extraction_text", lambda data, name: (None, ""))
    monkeypatch.setattr(ti, "_pdf_page_count", lambda data: 30)
    monkeypatch.setattr(ti, "_iter_pdf_chunks",
                        lambda data: iter([(1, 25, b"a"), (26, 30, b"b")]))
    doc = ti.Document(id=1, project_co="X LLC", category="ppa", filename="ppa.pdf")
    ti.extract_document(doc, b"%PDF")
    assert _sent_ids(docs) == [("terms_extract_system", "terms_extract_chunk")] * 2
    assert "pages 26-30 of 30" in docs.calls[1][0][1]

    monkeypatch.setattr(ti, "to_extraction_text", lambda data, name: ("text/plain", "rent $5"))
    ti.extract_document(ti.Document(1, "X LLC", "lease", "lease.docx"), b"")
    ti.reconcile_document(doc, {"fields": {}})
    assert _sent_ids(js, 1) == [("terms_extract_system",), ("terms_reconcile_system",)]
    assert js.calls[0][0][1].prompt_id == "terms_extract_text"


def test_covenant_extractor_sends_tracked_prompts(monkeypatch, tmp_path):
    cov = _load("extract_covenants_under_test", ROOT / "scripts" / "extract_covenants.py")
    import core.gemini_helper as gh
    rec = _Recorder({"covenants": []})
    monkeypatch.setattr(gh, "call_gemini_with_documents", rec)
    monkeypatch.setattr(cov, "_pdf_page_count", lambda path: 30)
    monkeypatch.setattr(cov, "_iter_chunks",
                        lambda path, n: iter([(1, 25, b"a"), (26, 30, b"b")]))
    pdf = tmp_path / "loan.pdf"
    pdf.write_bytes(b"%PDF")
    cov.extract_from_pdf(pdf)
    assert _sent_ids(rec) == [("covenant_extract_system", "covenant_extract_chunk")] * 2
    assert rec.calls[0][1]["task"] == "covenants"


# ── Load-bearing rules survive the move ──────────────────────────────────────

def test_classifier_decides_ar_vs_ap_by_the_biller_on_the_document():
    system = prompts.render("ap_classify_system", parent="Parent Co",
                            domain="parent.example.com",
                            entity_list="    Alpha Solar LLC\n    Beta Solar LLC")
    flat = " ".join(system.split())
    assert "Judge by the BILLER printed on the document" in flat
    assert "an internal email sender does NOT make the attachment ours" in flat
    assert "Only classify as AR when Parent Co or a portfolio LLC is the biller ON THE DOCUMENT" in flat
    assert "(SPVs managed by Parent Co):\n    Alpha Solar LLC\n    Beta Solar LLC\n" in system

    user = prompts.render("ap_classify_user", sender="s", subject="t", vendor_list="",
                          domain_list="", document_text="d", parent="", domain="")
    assert ("Decide AR vs AP from the BILLER PRINTED ON THE DOCUMENT, not from the "
            "email sender.") in user
    assert "our parent company" in user and "(none on record yet)" in user


def test_classifier_fallbacks_name_what_is_unconfigured():
    system = prompts.render("ap_classify_system", parent="", domain="", entity_list="")
    assert "PARENT COMPANY: (parent company not configured)" in system
    assert "Domains: (no domain configured)" in system
    assert "    (none configured)\n" in system


def test_terms_extract_keeps_the_envelope_and_the_no_quote_rule():
    bare = prompts.render("terms_extract_system", category="", field_list="")
    assert '{"fields": [' in bare and "An empty list is a valid answer." in bare
    assert "No quote, no field." in bare
    assert "Never infer a market-standard value" in bare
    assert bare.endswith("return the same result.\n"), "no category → bare rules only"


def test_every_terms_category_gets_its_hint():
    import agents.terms_ingestion as ti
    for category in ti.SECTION_MAP:
        system = prompts.render("terms_extract_system", category=category, field_list="a, b")
        tail = system.split(f"This is a {category.upper()} document. ", 1)[1]
        hint = tail.split("\n", 1)[0]
        assert len(hint) > 20, f"category {category!r} has no hint in terms_extract_system.md"
        assert system.endswith("\nExtraction target fields: a, b")


def test_terms_chunk_page_numbers_are_excerpt_relative():
    user = prompts.render("terms_extract_chunk", filename="f.pdf", first=26, last=50,
                          total_pages=60)
    assert "This is pages 26-50 of 60." in user
    assert "page number WITHIN THIS EXCERPT, counting its first page as 1" in user
    assert "This is the document." in prompts.render(
        "terms_extract_chunk", filename="f.pdf", first=1, last=1, total_pages=0)


def test_reconciler_never_invents_values():
    text = prompts.render("terms_reconcile_system")
    assert "Do not invent values." in text
    assert "set confidence to the LOWER of the disagreeing sources" in text


def test_covenant_prompt_proposes_only_what_the_document_states():
    system = prompts.render("covenant_extract_system")
    assert "Never infer a market-standard value" in system
    assert "return an empty list" in system
    assert "TRIGGER" in system and "covenant breach is a default" in system
    user = prompts.render("covenant_extract_chunk", filename="l.pdf", first=1, last=25,
                          total_pages=76)
    assert "This is pages 1-25 of 76." in user and "many pages legitimately do not" in user


def test_vendor_folder_match_never_invents_a_folder():
    text = " ".join(prompts.render("ap_vendor_folder_match_system").split())
    assert "You MUST return a folder copied EXACTLY from the provided list, or null." in text
    assert "Guessing is worse than returning null" in text
    assert "Different companies that merely share a word are NOT a match" in text


def test_invoice_extraction_maps_billed_to_known_llcs():
    text = prompts.render("ap_invoice_extract", llcs="- Alpha Solar LLC", invoice_text="x")
    assert "Known Project Cos (use these exactly if matched):\n- Alpha Solar LLC" in text
    assert '"billed_to_llc"' in text and "Invoice text:\n---\nx\n---\n" in text


def test_folder_routing_keeps_its_matching_rules():
    text = prompts.render("ap_folder_route", vendor_name="Acme", pdf_text="t",
                          folder_list="  - Acme")
    assert "Match primarily on vendor / company name." in text
    assert "Return confidence < 0.5 if you are not sure." in text
