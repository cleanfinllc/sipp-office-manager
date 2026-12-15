"""The 25-page chunking, exercised against real multi-page PDFs (W6).

PR #92 verified `register → propose → approve → apply` end to end and never
touched `extract_document`. The one existing PDF test passes `b"%PDF-1.4 ..."`
with `_pdf_page_count` mocked to 0, so `_iter_pdf_chunks` yields the whole blob
and **the chunking has never executed**.

Chunking exists to stop one failure: a long contract read only in part, coming
back "no terms found", and that being indistinguishable from a contract that
genuinely imposes none. A silently-wrong "none" here becomes an Asset Terms
proposal nobody makes, which is the same false comfort as `min=0.00` passing
every DSCR.

Gemini is recorded, not called — every response below is a fixture keyed by the
page range the chunk claims to cover.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agents.terms_ingestion as ti  # noqa: E402

fitz = pytest.importorskip("fitz", reason="PyMuPDF builds the multi-page fixtures")


def _pdf(pages: int, text_at: dict[int, str] | None = None) -> bytes:
    """A real PDF of `pages` pages, optionally with text on specific 1-based pages."""
    text_at = text_at or {}
    doc = fitz.open()
    for i in range(1, pages + 1):
        page = doc.new_page()
        page.insert_text((60, 80), text_at.get(i, f"Page {i}"), fontsize=11)
    data = doc.tobytes()
    doc.close()
    return bytes(data)


def _doc(filename="PPA_Long.pdf"):
    return ti.Document(id=1, project_co="Acme Solar LLC", category="ppa",
                       filename=filename, stored_path=f"x/{filename}")


class _Recorder:
    """Stands in for call_gemini_with_documents, keyed by the chunk's page range.

    Records what it was asked so the test can assert the chunk boundaries the
    caller actually used, rather than trusting the returned counters.
    """

    def __init__(self, by_scope: dict[str, dict | None], default=None):
        self.by_scope = by_scope
        self.default = default
        self.scopes: list[str] = []

    def __call__(self, system, user, documents, **kw):
        import re
        m = re.search(r"pages (\d+)-(\d+) of (\d+)", user)
        scope = f"{m.group(1)}-{m.group(2)}" if m else "whole"
        self.scopes.append(scope)
        # Each chunk must be a real, independently-parsable PDF.
        blob, mime = documents[0]
        assert mime == "application/pdf"
        with fitz.open(stream=blob, filetype="pdf") as d:
            assert d.page_count > 0
        return self.by_scope.get(scope, self.default)


def _run_extract(data, recorder):
    from core import gemini_helper
    with patch.object(gemini_helper, "call_gemini_with_documents", side_effect=recorder):
        return ti.extract_document(_doc(), data)


# ── Chunk boundaries ─────────────────────────────────────────────────────────

def test_short_document_is_one_chunk_and_not_split():
    rec = _Recorder({}, default={"fields": {"ppa.rate_per_kwh": "0.085"}})
    result = _run_extract(_pdf(5), rec)
    assert result["pages"] == 5
    assert result["chunks"] == 1
    assert rec.scopes == ["1-5"]
    assert result["error"] is None


def test_a_document_over_the_limit_is_split_at_25_pages():
    rec = _Recorder({}, default={"fields": {}})
    result = _run_extract(_pdf(60), rec)
    assert ti.CHUNK_PAGES == 25
    assert rec.scopes == ["1-25", "26-50", "51-60"], rec.scopes
    assert result["chunks"] == 3
    assert result["pages_read"] == 60


def test_exactly_the_limit_is_still_one_chunk():
    """An off-by-one here would double the API cost of every 25-page contract."""
    rec = _Recorder({}, default={"fields": {}})
    result = _run_extract(_pdf(ti.CHUNK_PAGES), rec)
    assert result["chunks"] == 1
    assert rec.scopes == [f"1-{ti.CHUNK_PAGES}"]


def test_one_page_over_the_limit_splits_into_two():
    rec = _Recorder({}, default={"fields": {}})
    _run_extract(_pdf(ti.CHUNK_PAGES + 1), rec)
    assert rec.scopes == ["1-25", "26-26"]


# ── The failure chunking exists to prevent ───────────────────────────────────

def test_a_term_only_in_the_last_chunk_is_still_found():
    """The whole point. A rate on page 58 of 60 is invisible to any
    implementation that reads the first chunk and stops."""
    rec = _Recorder({
        "1-25": {"fields": {}},
        "26-50": {"fields": {}},
        "51-60": {"fields": {"ppa.rate_per_kwh": "0.0925"}},
    })
    result = _run_extract(_pdf(60), rec)
    assert result["fields"].get("ppa.rate_per_kwh") == "0.0925"
    assert result["error"] is None


def test_a_partial_read_that_found_nothing_is_flagged_not_reported_as_none():
    """THE defect. Two chunks answer nothing at all and the rest are empty:
    'no terms in this contract' and 'we never read most of it' must not look
    the same to whoever reviews the document row."""
    rec = _Recorder({
        "1-25": None,          # no response at all
        "26-50": None,
        "51-60": {"fields": {}},
    })
    result = _run_extract(_pdf(60), rec)
    assert result["fields"] == {}
    assert result["error"], "an unread document must never report a silent 'none found'"
    assert "pages 1-25" in result["error"]
    assert "pages 26-50" in result["error"]
    assert "NOT reliable" in result["error"]
    assert result["pages_read"] == 10 and result["pages"] == 60


def test_pages_read_counts_only_chunks_that_answered():
    rec = _Recorder({"1-25": {"fields": {}}, "26-50": None, "51-60": {"fields": {}}})
    result = _run_extract(_pdf(60), rec)
    assert result["pages_read"] == 35, "a chunk with no response cannot count as read"
    assert "pages 26-50" in result["error"]


def test_a_failed_chunk_is_reported_even_when_other_chunks_found_terms():
    """Fields present must not mask a partial read — the missing pages could
    hold a rate escalator that changes every invoice."""
    rec = _Recorder({
        "1-25": {"fields": {"ppa.rate_per_kwh": "0.085"}},
        "26-50": None,
        "51-60": {"fields": {}},
    })
    result = _run_extract(_pdf(60), rec)
    assert result["fields"].get("ppa.rate_per_kwh") == "0.085"
    assert result["error"] and "pages 26-50" in result["error"]


# ── Merge semantics ──────────────────────────────────────────────────────────

def test_the_earliest_chunk_wins_a_repeated_field():
    """Contracts restate terms in later summary or exhibit pages. The operative
    clause is the earlier one, so a later restatement must not overwrite it."""
    rec = _Recorder({
        "1-25": {"fields": {"ppa.rate_per_kwh": "0.085"}},
        "26-50": {"fields": {"ppa.rate_per_kwh": "0.0925"}},
        "51-60": {"fields": {}},
    })
    result = _run_extract(_pdf(60), rec)
    assert result["fields"]["ppa.rate_per_kwh"] == "0.085"


def test_fields_from_different_chunks_are_all_kept():
    rec = _Recorder({
        "1-25": {"fields": {"ppa.rate_per_kwh": "0.085"}},
        "26-50": {"fields": {"ppa.term_years": "20"}},
        "51-60": {"fields": {"ppa.escalator_pct": "2.0"}},
    })
    result = _run_extract(_pdf(60), rec)
    assert set(result["fields"]) == {"ppa.rate_per_kwh", "ppa.term_years",
                                     "ppa.escalator_pct"}


# ── Each chunk is genuinely a separate, valid PDF ────────────────────────────

def test_each_chunk_carries_only_its_own_pages():
    """A chunk that still contained the whole document would make the page
    ranges a lie and quietly re-send the entire file three times."""
    seen = []

    def spy(system, user, documents, **kw):
        with fitz.open(stream=documents[0][0], filetype="pdf") as d:
            seen.append((d.page_count, d[0].get_text().strip()))
        return {"fields": {}}

    from core import gemini_helper
    with patch.object(gemini_helper, "call_gemini_with_documents", side_effect=spy):
        ti.extract_document(_doc(), _pdf(60))

    assert [c for c, _ in seen] == [25, 25, 10]
    assert [t for _, t in seen] == ["Page 1", "Page 26", "Page 51"]


def test_an_unparsable_pdf_falls_back_to_a_single_whole_file_call():
    """`b'not a pdf'` must still reach Gemini once — Gemini's OCR is more
    capable than PyMuPDF's parser, and silently dropping the document would be
    worse than trying."""
    rec = _Recorder({}, default={"fields": {}})

    def spy(system, user, documents, **kw):
        rec.scopes.append("whole")
        return {"fields": {}}

    from core import gemini_helper
    with patch.object(gemini_helper, "call_gemini_with_documents", side_effect=spy):
        result = ti.extract_document(_doc(), b"definitely not a pdf")
    assert rec.scopes == ["whole"]
    assert result["chunks"] == 1


# ── The envelope Gemini actually returns ─────────────────────────────────────
#
# Found by the first live extraction ever attempted (2026-08-11). Against a real
# 30-page PPA, gemini-2.5-flash answered with a TOP-LEVEL JSON LIST of field
# records — which is exactly what EXTRACT_SYSTEM described, since it specified
# the per-field record shape and never stated the envelope. `extract_document`
# did `parsed.get("fields")` and died:
#
#     AttributeError: 'list' object has no attribute 'get'
#
# That is every PDF extraction the engine has ever attempted. The exception
# reached `_run_extraction`, which stamped the document `failed`. Nine mocked
# tests passed throughout, because every fixture returned `{"fields": {...}}` —
# written to match the parser rather than the model.

_REC = {"key": "ppa.rate_per_kwh", "value": "0.085", "unit": "$/kWh",
        "page": 3, "quote": "Buyer shall pay $0.085 per kWh", "confidence": 1.0}


@pytest.mark.parametrize("shape,payload", [
    ("top-level list (what Gemini really sent)", [_REC]),
    ("fields as a list", {"fields": [_REC]}),
    ("fields as a map", {"fields": {"ppa.rate_per_kwh": _REC}}),
    ("bare {key: record} map", {"ppa.rate_per_kwh": _REC}),
])
def test_every_envelope_gemini_may_return_is_accepted(shape, payload):
    got = ti._normalise_extracted_fields(payload)
    assert "ppa.rate_per_kwh" in got, shape
    rec = got["ppa.rate_per_kwh"]
    assert (rec["value"] if isinstance(rec, dict) else rec) == "0.085"


def test_a_top_level_list_survives_the_whole_extract_path():
    """The end-to-end version of the crash: a real chunked PDF whose chunks each
    answer with a bare list."""
    rec = _Recorder({"1-25": [_REC], "26-30": []})
    result = _run_extract(_pdf(30), rec)
    assert result["error"] is None
    assert result["fields"]["ppa.rate_per_kwh"]["value"] == "0.085"
    assert result["pages_read"] == 30


@pytest.mark.parametrize("payload", [None, {}, [], {"fields": []}, {"fields": None},
                                     "not json", 42, [None, "x"], [{"no_key": 1}]])
def test_junk_normalises_to_empty_rather_than_raising(payload):
    """An extractor that raises on a malformed answer takes the whole document
    down; one that returns {} lets the partial-read guard report it properly."""
    assert ti._normalise_extracted_fields(payload) == {}


def test_records_without_a_key_are_dropped_not_guessed():
    got = ti._normalise_extracted_fields([{"value": "0.085"}, _REC])
    assert list(got) == ["ppa.rate_per_kwh"]


def test_first_record_wins_within_one_response():
    later = dict(_REC, value="0.99")
    got = ti._normalise_extracted_fields([_REC, later])
    assert got["ppa.rate_per_kwh"]["value"] == "0.085"


def test_the_prompt_states_the_envelope_it_expects():
    """The crash existed because EXTRACT_SYSTEM described a record and never an
    envelope, so the model chose one. RECONCILE_SYSTEM always stated its own."""
    assert '{"fields": [' in ti.EXTRACT_SYSTEM
    assert "Return a JSON object" in ti.EXTRACT_SYSTEM


# ── "found nothing" is not "no response" ─────────────────────────────────────

def test_an_empty_answer_counts_as_pages_read():
    """EXTRACT_SYSTEM says an empty list is a valid answer, and it is the common
    one — most pages of a contract state no extractable term. `if not parsed`
    scored `[]` as "no response", so an ordinary document reported
    "only 25/60 pages read — 'none found' is NOT reliable". A warning that fires
    on everything stops being read."""
    rec = _Recorder({"1-25": [], "26-50": [], "51-60": [_REC]})
    result = _run_extract(_pdf(60), rec)
    assert result["pages_read"] == 60
    assert result["error"] is None
    assert result["fields"]["ppa.rate_per_kwh"]["value"] == "0.085"


def test_an_empty_fields_envelope_also_counts_as_read():
    rec = _Recorder({}, default={"fields": []})
    result = _run_extract(_pdf(60), rec)
    assert result["pages_read"] == 60 and result["error"] is None


def test_no_response_still_counts_as_unread():
    """The distinction has to survive in both directions."""
    rec = _Recorder({"1-25": None, "26-50": [], "51-60": []})
    result = _run_extract(_pdf(60), rec)
    assert result["pages_read"] == 35
    assert "pages 1-25" in result["error"]


@pytest.mark.parametrize("answer,answered", [
    (None, False), ({}, False), ([], True), ([_REC], True),
    ({"fields": []}, True), ({"fields": {}}, True), ("", False),
])
def test_chunk_answered_classification(answer, answered):
    assert ti._chunk_answered(answer) is answered


# ── Page numbers are document pages, not excerpt pages ───────────────────────

def test_pages_from_a_later_chunk_are_offset_to_document_pages():
    """Observed live 2026-08-11: a clause on document page 28 came back as
    page 3, because chunk 2 is a standalone PDF whose own first page is 1. The
    quote proves the extraction; the page number is what sends a human to the
    clause — and page 3 of a PPA is the recitals."""
    rec = _Recorder({
        "1-25": [],
        "26-30": [dict(_REC, key="ppa.term_years", page=3)],
    })
    result = _run_extract(_pdf(30), rec)
    assert result["fields"]["ppa.term_years"]["page"] == 28


def test_the_first_chunk_is_not_offset():
    rec = _Recorder({"1-25": [dict(_REC, page=3)], "26-30": []})
    result = _run_extract(_pdf(30), rec)
    assert result["fields"]["ppa.rate_per_kwh"]["page"] == 3


def test_a_single_chunk_document_is_untouched():
    rec = _Recorder({"1-10": [dict(_REC, page=7)]})
    result = _run_extract(_pdf(10), rec)
    assert result["fields"]["ppa.rate_per_kwh"]["page"] == 7


@pytest.mark.parametrize("page", [None, "", "n/a", {"x": 1}])
def test_an_unusable_page_value_is_left_alone_not_crashed_on(page):
    rec = _Recorder({"1-25": [], "26-30": [dict(_REC, page=page)]})
    result = _run_extract(_pdf(30), rec)
    assert result["fields"]["ppa.rate_per_kwh"]["page"] == page


def test_the_chunk_prompt_asks_for_excerpt_relative_pages():
    """The offset is only correct because the prompt pins the convention. If one
    side changes, page numbers silently drift by up to 25."""
    seen = []
    rec = _Recorder({}, default=[])

    def spy(system, user, documents, **kw):
        seen.append(user)
        return rec(system, user, documents, **kw)

    from core import gemini_helper
    with patch.object(gemini_helper, "call_gemini_with_documents", side_effect=spy):
        ti.extract_document(_doc(), _pdf(30))
    assert all("WITHIN THIS EXCERPT" in u for u in seen), seen


# ── Prompt rules earned by the first real-contract run ───────────────────────
#
# A live extraction against an executed, scanned 23-page PPA (2026-08-11)
# behaved correctly on the expensive question — it did NOT turn an "Expected
# First Year Energy Production ... (estimated)" figure into
# guarantee.guaranteed_kwh_per_year — but it made two smaller errors that the
# prompt did not forbid. Both are pinned here because the fix is a prompt rule,
# and a prompt rule with no test is a comment.

def test_prompt_rejects_a_field_with_no_quote():
    """One field came back with a 1,300-character `value` and no quote at all.
    The quote is the only thing that makes human review possible — CLAUDE.md
    says so for covenants and the same applies here."""
    p = ti.EXTRACT_SYSTEM
    assert "No quote, no field" in p
    assert "`quote` is never null" in p


def test_prompt_forbids_prose_in_a_value():
    """`value` lands in a terms column and is what an approver reads in the
    proposal list. A paragraph there is not a term."""
    p = ti.EXTRACT_SYSTEM
    assert "`value` is a value, not prose" in p
    assert "Never a\n  paragraph" in p or "Never a paragraph" in p.replace("\n  ", " ")


def test_prompt_refuses_a_disclaimed_figure_as_the_operative_term():
    """The run reported ppa.start_date = 2021-09-30, quoting
    "Anticipated Commercial Operation Date: 9/30/2021 (for informational
    purposes only)" — a value the document disclaims in the same sentence. The
    term actually runs from the Commercial Operation Date, so a fixed start date
    shifts every escalation anniversary and invoicing period after it.

    The estimate-vs-guarantee case is the same shape and far more expensive:
    guarantee.shortfall_rate hangs off a guarantee that was never given."""
    p = ti.EXTRACT_SYSTEM
    for word in ("anticipated", "estimated", "projected", "expected",
                 "for informational purposes only"):
        assert word in p, word
    assert "is not a production guarantee" in p
    assert "is not a start date" in p


def test_the_never_infer_rule_is_still_there():
    """The rule that carried the live run. Everything above is an addition to
    it, never a replacement."""
    assert "Never infer a market-standard value" in ti.EXTRACT_SYSTEM
