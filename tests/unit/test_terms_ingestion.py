"""Unit tests for agents/terms_ingestion.py — mapping, parsing, model resolution.

These tests exercise the deterministic pieces of the Asset Terms AI ingestion
engine without any LLM, Drive, or database. Gemini calls are mocked at the
`core.gemini_helper` boundary because both `extract_document` and
`reconcile_document` import `call_gemini_with_documents` / `call_gemini_json`
locally inside the function body.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agents.terms_ingestion as ti  # noqa: E402


@pytest.mark.parametrize("key,expected_table", [
    ("ppa.rate_per_kwh", "contracts.terms"),
    ("ppa.structure", "om.ppa_rate_schedule"),
    ("guarantee.guaranteed_kwh_per_year", "om.ppa_production_guarantees"),
    ("lease.annual_rent", "contracts.terms"),
    ("lease.security_deposit", "finance.sale_leasebacks"),
    ("funding.principal", "finance.debt_instruments"),
    ("funding.min_dscr", "finance.covenants"),
    ("te.asset_basis", "finance.tax_equity_partnerships"),
])
def test_resolve_target_maps_schema_keys(key, expected_table):
    table, tkey, _label = ti._resolve_target(key)
    assert table == expected_table
    assert tkey  # every key must carry a natural key


def test_section_schema_has_no_duplicate_keys():
    seen = set()
    for fields in ti.SECTION_MAP.values():
        for skey, _t, _tk, _l in fields:
            assert skey not in seen, f"duplicate schema key {skey}"
            seen.add(skey)


def test_pdf_stays_binary_for_gemini():
    mime, text = ti.to_extraction_text(b"%PDF-1.4 ... fake", "PPA_Acme.pdf")
    assert mime is None
    assert text == ""


def test_xlsx_parses_to_text():
    import io
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["RatePerKwh", "0.085"])
    buf = io.BytesIO()
    wb.save(buf)
    mime, text = ti.to_extraction_text(buf.getvalue(), "terms.xlsx")
    assert mime == "text/plain"
    assert "RatePerKwh" in text
    assert "0.085" in text


def test_plain_text_decode():
    mime, text = ti.to_extraction_text(b"rate = 0.085", "terms.txt")
    assert mime == "text/plain"
    assert "0.085" in text


@patch("core.llm_client.LLMConfig.from_config")
def test_gemini_models_reads_the_terms_tasks(mock_cfg):
    from core.llm_client import LLMConfig
    mock_cfg.return_value = LLMConfig(
        gemini_model="m-default",
        tasks={"terms_extract": {"model": "m-ext"}, "terms_reconcile": {"model": "m-rec"}})
    assert ti._gemini_models() == ("m-ext", "m-rec")


@patch("core.llm_client.LLMConfig.from_config")
def test_gemini_models_fallback_on_missing_config(mock_cfg):
    mock_cfg.side_effect = Exception("missing")
    from core.llm_client import LLMConfig
    # The fallback must be the product default, not a literal restated here.
    assert ti._gemini_models() == (LLMConfig().gemini_model, LLMConfig().gemini_model)


def test_extract_pdf_routes_to_document_ingest():
    # extract_document imports call_gemini_with_documents locally, so the mock
    # must live at the core.gemini_helper boundary.
    from core import gemini_helper
    from agents import terms_ingestion as ti_mod
    with patch.object(gemini_helper, "call_gemini_with_documents",
                      side_effect=lambda *a, **k: {"fields": {"ppa.rate_per_kwh": "0.085"}}), \
         patch.object(ti_mod, "_pdf_page_count", return_value=0):
        doc = ti_mod.Document(id=1, project_co="Acme Solar LLC", category="ppa",
                              filename="PPA_Acme.pdf", stored_path="x/PPA_Acme.pdf")
        result = ti_mod.extract_document(doc, b"%PDF-1.4 ...")
    assert result["fields"].get("ppa.rate_per_kwh") == "0.085"


def test_extract_text_calls_json():
    # Same local-import boundary: patch core.gemini_helper.call_gemini_json.
    from core import gemini_helper
    from agents import terms_ingestion as ti_mod
    with patch.object(gemini_helper, "call_gemini_json",
                      return_value={"fields": {"ppa.rate_per_kwh": "0.085"}}), \
         patch.object(ti_mod, "to_extraction_text",
                      return_value=("text/plain", "rate 0.085")):
        doc = ti_mod.Document(id=1, project_co="Acme Solar LLC", category="ppa",
                              filename="terms.txt")
        result = ti_mod.extract_document(doc, b"rate 0.085")
    assert result["fields"].get("ppa.rate_per_kwh") == "0.085"


def test_reconcile_sends_current_and_siblings():
    # reconcile_document imports call_gemini_json locally, so the mock must be
    # on core.gemini_helper; current_terms_for is a module-level function so it
    # is patched on agents.terms_ingestion. Assert the call args while the mock
    # is still active (inside the with block).
    from core import gemini_helper
    from agents import terms_ingestion as ti_mod
    with patch.object(gemini_helper, "call_gemini_json") as mock_json, \
         patch.object(ti_mod, "current_terms_for",
                      return_value={"ppa": {"rate_per_kwh": 0.08}}):
        mock_json.return_value = {"fields": [
            {"key": "ppa.rate_per_kwh", "proposed_value": "0.085",
             "confidence": 0.9, "page_ref": "p.3",
             "source_quote": '"...$0.085..."'}
        ]}
        doc = ti_mod.Document(id=1, project_co="Acme Solar LLC", category="ppa",
                              filename="PPA_Acme.pdf")
        siblings = [{"filename": "other.pdf", "fields": {"ppa.escalator_pct": "2.0"}}]
        rec = ti_mod.reconcile_document(
            doc, {"fields": {"ppa.rate_per_kwh": "0.085"}}, siblings)
        fields = rec["fields"]
        assert fields[0]["key"] == "ppa.rate_per_kwh"
        # current DB values were passed into the reconcile call
        call_user = mock_json.call_args.args[1]
        assert "current" in call_user
        assert '"rate_per_kwh": 0.08' in call_user


def test_num_or_none():
    assert ti._num_or_none("2.0") == 2.0
    assert ti._num_or_none(3) == 3.0
    assert ti._num_or_none(None) is None
    assert ti._num_or_none("not-a-number") == "not-a-number"


def test_parse_value_json_or_plain():
    # json.loads coerces the bare number to a float; a JSON-quoted string stays str.
    assert ti._parse_value('"0.085"') == "0.085"
    assert ti._parse_value("0.085") == 0.085
    assert ti._parse_value(None) is None