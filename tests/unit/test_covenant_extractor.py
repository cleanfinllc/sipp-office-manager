"""The covenant extractor proposes; it must never apply.

A covenant threshold decides whether an entity is reported in breach to a
lender. Everything in this area has failed the same way — `min=0.00` passing
every DSCR, a reserve "fully funded" against a balance nobody read — so an
extracted number must reach config only through a human who has read the quote
it came from.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "extract_covenants.py"


def _one_page_pdf(path: Path) -> Path:
    """A real (if trivial) PDF — the extractor chunks by page, so a fake byte
    string is not a valid fixture."""
    import fitz
    doc = fitz.open()
    doc.new_page().insert_text((60, 80), "Test lease document", fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


@pytest.fixture(scope="module")
def extractor():
    spec = importlib.util.spec_from_file_location("_extract_covenants", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_extract_covenants"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_writes_nothing_to_the_database():
    """No INSERT/UPDATE anywhere — proposals only, by construction."""
    src = SCRIPT.read_text().upper()
    for verb in ("INSERT INTO", "UPDATE ", "DELETE FROM"):
        assert verb not in src, (
            f"extract_covenants.py contains {verb!r}. It must propose covenants "
            "for human review, never write them."
        )
    assert "GET_CONNECTION" not in src, "the extractor must not open a DB connection"


def test_prompt_forbids_inventing_a_threshold(extractor):
    p = extractor.SYSTEM_PROMPT
    assert "Never infer a market-standard value" in p
    assert "do not manufacture one" in p


def test_prompt_requires_a_verbatim_quote_and_page(extractor):
    """The quote is what makes review possible — without it nothing is checkable."""
    p = extractor.SYSTEM_PROMPT
    assert "verbatim" in p.lower()
    assert "page" in p.lower()
    assert "Do not paraphrase" in p


def test_prompt_separates_a_cash_trap_trigger_from_a_covenant(extractor):
    """A trigger diverts cash; a covenant breach is a default. Conflating them
    would report an entity in breach for crossing a threshold that only moves
    money."""
    assert "TRIGGER" in extractor.SYSTEM_PROMPT


def test_missing_gemini_response_is_an_error_not_an_empty_result(extractor, tmp_path,
                                                                monkeypatch):
    """A failed call must not look like 'this document has no covenants'."""
    pdf = _one_page_pdf(tmp_path / "doc.pdf")
    monkeypatch.setattr("core.gemini_helper.call_gemini_with_documents",
                        lambda *a, **k: None)
    out = extractor.extract_from_pdf(pdf)
    assert out["covenants"] == []
    assert out["error"], "a failed extraction must report an error, not silence"


def test_parsed_covenants_are_returned_verbatim(extractor, tmp_path, monkeypatch):
    pdf = _one_page_pdf(tmp_path / "lease.pdf")
    payload = {
        "document_type": "lease",
        "borrower_or_lessee": "Example Solar Project LLC",
        "covenants": [{
            "covenant_type": "dscr", "threshold": 1.25, "operator": ">=",
            "measurement_freq": "quarterly", "page": 2,
            "quote": "a Debt Service Coverage Ratio of not less than 1.25 to 1.00",
            "confidence": 1.0,
        }],
    }
    monkeypatch.setattr("core.gemini_helper.call_gemini_with_documents",
                        lambda *a, **k: payload)
    out = extractor.extract_from_pdf(pdf)
    assert out["error"] is None
    assert out["document_type"] == "lease"
    c = out["covenants"][0]
    assert (c["covenant_type"], c["threshold"], c["operator"]) == ("dscr", 1.25, ">=")
    assert c["quote"].startswith("a Debt Service Coverage Ratio")


def test_gemini_document_helper_exists_and_is_deterministic():
    """Extraction runs on the shared JSON path, whose determinism comes from the
    JSON mime type plus a pinned thinking_level (the "covenants" task) —
    temperature is ignored on Gemini 3.x, so it must not be relied on or sent.
    The same document must not yield a different threshold on a re-read."""
    import inspect
    from core.gemini_helper import call_gemini_with_documents  # noqa: F401
    from core.llm_client import _GeminiBackend
    src = inspect.getsource(_GeminiBackend.generate_json_with_documents)
    assert "self._json(" in src and "response_mime_type" in src
    assert "temperature" not in src
    # And the extractor really does run under its own task.
    assert 'task="covenants"' in Path("scripts/extract_covenants.py").read_text()
    assert "application/pdf" not in src, "mime type comes from the caller, not hardcoded"
