"""Entity detection in the file renamer is CONFIG-DERIVED, not a literal table.

On 2026-09-09 the renamer's first cloud run filed four documents as
``ExampleBank_LeaseInvoice_Unknown_5550012345_August_2026.pdf`` and friends, with
the entity name printed plainly in each document's remit-to block. The cause
was a hardcoded ``ENTITIES`` dict still holding the 2026-07-28 open-source
scrub's placeholders — ``"ENTITY1 SOLAR"`` for Riverton, ``"MAPELWOOD AV
SOLAR"`` (scrubbed AND misspelled) for Maplewood, nothing at all for Fairhaven.

Pine Hollow, Crestline and Lakeside SD kept working because the scrub missed
them, which is exactly why nobody noticed: the table was two-thirds correct,
so the failures looked like three awkward documents rather than a broken
lookup. Same family as a direct ``config/`` read returning CHANGE_ME — the
data is right there in ``config/local/`` and the code never asks for it.

These tests derive their expectations from the resolver, never from literals,
so they are valid against both a real tenant and the sanitized template.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from core.config_loader import get_config

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules/file-renamer/rename-workflow.py"


@pytest.fixture(scope="module")
def rw():
    spec = importlib.util.spec_from_file_location("rename_workflow", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _entity_records():
    raw = get_config("entities") or {}
    recs = raw.get("entities", raw)
    items = recs.items() if isinstance(recs, dict) else [(r.get("id"), r) for r in recs]
    return [(i, r) for i, r in items if isinstance(r, dict) and r.get("legal_name")]


def _code_only(path: Path) -> str:
    """Source with comments and string literals removed.

    A plain text scan cannot be used here: this file and the renamer both
    NAME the placeholders in prose while explaining the defect, so a naive
    scan fails on its own documentation. Comments and docstrings are where
    a dead pattern is harmless; a live one lives in code.
    """
    import io
    import tokenize
    out = []
    with open(path, "rb") as fh:
        for tok in tokenize.tokenize(io.BytesIO(fh.read()).readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            out.append(tok.string)
    return " ".join(out)


def test_no_scrub_placeholders_survive_in_source():
    """The literal table is gone. A placeholder in source is invisible: it
    parses, imports, matches nothing, and reports success on every document."""
    code = _code_only(SCRIPT)
    for bad in ("ENTITY1", "ENTITY2", "ENTITY3", "MAPELWOOD AV", "YourCompany"):
        assert bad not in code, f"open-source placeholder {bad!r} still in renamer code"


def test_entities_come_from_the_config_loader():
    """Positive half: the table must be BUILT from the resolver. Asserting only
    that placeholders are absent would pass on a table retyped with real names,
    which is the same defect one scrub away from recurring."""
    # Raw source here, not _code_only: the evidence IS a string literal
    # (`rec.get("invoice_name_aliases")`), which _code_only strips by design.
    src = SCRIPT.read_text(encoding="utf-8")
    assert "config_loader" in src and "get_config" in src
    assert "invoice_name_aliases" in src, \
        "entity patterns are not read from entities.json invoice_name_aliases"


def test_every_configured_entity_is_resolvable(rw):
    """Every entity in entities.json must have a token. Fairhaven had none at all,
    so its documents could not be named correctly by any input."""
    for _id, rec in _entity_records():
        legal = rec["legal_name"]
        assert rw.detect_entity(legal.upper()) != "Unknown", \
            f"{legal!r} resolves to Unknown"


def test_every_alias_resolves_to_its_own_entity(rw):
    """invoice_name_aliases are the spellings these documents actually use.
    An alias that resolves to a DIFFERENT entity is worse than one that
    resolves to nothing — it files the document under another company."""
    for _id, rec in _entity_records():
        token = rw.detect_entity(rec["legal_name"].upper())
        for alias in rec.get("invoice_name_aliases") or []:
            if len(alias) < rw._MIN_ALIAS_LEN:
                continue
            got = rw.detect_entity(f"INVOICE TO {alias.upper()} FOR SERVICES")
            assert got == token, f"alias {alias!r} -> {got}, expected {token}"


def test_established_tokens_are_preserved(rw):
    """An entity's ``filename_token`` outranks the derivation. Changing one
    orphans every document already filed under the old name."""
    pinned = [(i, r) for i, r in _entity_records() if r.get("filename_token")]
    if not pinned:
        pytest.skip("no entity in this tenant's entities.json pins a filename_token")
    for _id, rec in pinned:
        assert rw.detect_entity(rec["legal_name"].upper()) == rec["filename_token"]


def test_no_tenant_token_override_is_hardcoded():
    """Overrides are tenant data and live in entities.json. A dict in the
    script was scrubbed to a synthetic value and silently renamed a real
    entity's filed series (2026-11-13)."""
    src = (Path(__file__).resolve().parents[2]
           / "modules/file-renamer/rename-workflow.py").read_text()
    assert "_ENTITY_TOKEN_OVERRIDES" not in src


def test_parent_company_never_beats_a_project_company(rw):
    """The regression this ordering exists for.

    Every lease statement from one lessor carries the parent in its remit-to block —
    "Riverton Solar, LLC / 100 Example Way Suite 200 / c/o Example Capital" —
    so a flat longest-wins lookup files a Riverton statement under the parent
    whenever the parent's pattern is the longer string.
    """
    if not rw.PARENT_PATTERNS:
        pytest.skip("no parent company configured")
    parent = rw.PARENT_PATTERNS[0]
    for _id, rec in _entity_records():
        if rw.detect_entity(rec["legal_name"].upper()) == rw.PARENT_ENTITY:
            continue  # the parent's own record, if it is listed as an entity
        text = f"{rec['legal_name'].upper()} 100 EXAMPLE WAY C/O {parent} SEASIDE CA"
        assert rw.detect_entity(text) != rw.PARENT_ENTITY, \
            f"{rec['legal_name']} document resolved to the parent company"


def test_parent_is_used_when_no_project_company_matches(rw):
    """...but it is still a real fallback. A vendor invoice billed to the
    parent (Harlow Reed, Panel Polishers) must not come out Unknown."""
    if not rw.PARENT_PATTERNS:
        pytest.skip("no parent company configured")
    assert rw.detect_entity(f"BILL TO {rw.PARENT_PATTERNS[0]}") == rw.PARENT_ENTITY


def test_short_alias_does_not_match_inside_a_word(rw):
    """`in` was a bare substring test. "AR 2" matched "MAR 2" — March the 2nd
    on any dated document — filing it under an unrelated project company."""
    assert rw._matches("RIVERTON SOLAR", "RIVERTON")
    assert not rw._matches("STATEMENT DATED MAR 2 2026", "AR 2")
    assert not rw._matches("TRANSHAFTERING", "RIVERTON")


def test_gemini_fallback_fires_on_any_unknown_field():
    """The trigger was `billing_party or doc_type`, so a document whose biller
    and type both resolved never got a second look — which is how a statement
    with the entity printed on its face was filed as `_Unknown_`."""
    src = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"if \(?(.+?)\):\n\s+g = _gemini_extract_fields", src, re.S)
    assert m, "Gemini fallback trigger not found"
    cond = " ".join(m.group(1).split())
    for field in ("billing_party", "doc_type", "entity", "month", "year"):
        assert field in cond, f"fallback trigger ignores {field}: {cond!r}"


# ── The Gemini fallback must not undo what the config table decided ──────────
#
# The 2026-09-10 corrective run REGRESSED 10 of 13 files: widening the fallback
# trigger (correct) exposed every document to two merge rules that had been
# inert while the trigger was narrow (not correct).

def test_gemini_entity_is_resolved_through_the_config_table(rw):
    """A model reads the name off the page; it does not know our token.

    Pascal-casing its answer produced RivertonSolarLLC, LakesideCcSolarLLC and
    PineHollowGrangeSolarLLC — and defeated _ENTITY_TOKEN_OVERRIDES, whose
    entire job is keeping a filed series stable.
    """
    for _id, rec in _entity_records():
        expected = rw.detect_entity(rec["legal_name"].upper())
        # the shape a model actually returns: legal name, comma, suffix
        spoken = rec["legal_name"].replace(" LLC", ", LLC")
        assert rw._canonical_entity(spoken) == expected, \
            f"{spoken!r} -> {rw._canonical_entity(spoken)!r}, expected {expected!r}"


def test_unrecognised_entity_falls_back_rather_than_vanishing(rw):
    """An entity genuinely not in config must not silently become ''."""
    assert rw._canonical_entity("Some Vendor Nobody Configured Inc") == ""


def test_gemini_date_cannot_overwrite_a_resolved_date():
    """The override is gated on `hard_doc` — the regexes failing on the DOCUMENT
    — not on any one field being absent. Unconditionally, it moved a Cedar County
    property-tax bill and a Panel Polishers invoice from July to August while
    the fallback was there for an unrelated gap."""
    src = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"gm = _ok\(g\.get\(\"month\"\)\)\.title\(\)\n\s+if (.+?):", src)
    assert m, "month merge not found"
    assert "hard_doc" in m.group(1) and 'month == "Unknown"' in m.group(1), \
        f"month override is not gated: {m.group(1)!r}"
    y = re.search(r"gy = _ok\(g\.get\(\"year\"\)\)\n\s+if (.+?):", src)
    assert y and "hard_doc" in y.group(1) and 'year == "Unknown"' in y.group(1), \
        f"year override is not gated: {y.group(1) if y else None!r}"


def test_entities_load_with_the_repo_root_off_sys_path(tmp_path):
    """Run the script the way the AGENT runs it, not the way pytest imports it.

    BaseAgent executes with cwd=modules/file-renamer and no repo root on
    sys.path. The config-derived entity table sat ABOVE the sys.path insert, so
    it raised "No module named 'core'" on every cloud run — while every test
    here passed, because pytest imports from the repo root where cwd resolves
    `core` implicitly. Twelve green tests, ten mis-filed documents.

    Same shape as tests/unit/test_gcp_job_name.py masking `infra/` from
    sys.modules: reproduce the import environment, not just the code path.
    """
    import subprocess
    import sys as _sys

    probe = tmp_path / "probe.py"
    probe.write_text(
        "import importlib.util as u\n"
        f"spec = u.spec_from_file_location('rw', {str(SCRIPT)!r})\n"
        "m = u.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "assert m.ENTITIES, 'entity table is EMPTY'\n"
        "assert m.PARENT_ENTITY, 'parent company token is empty'\n"
        "print('OK', len(m.ENTITIES))\n"
    )
    env = {k: v for k, v in __import__("os").environ.items() if k != "PYTHONPATH"}
    r = subprocess.run(
        [_sys.executable, str(probe)],
        cwd=str(SCRIPT.parent),           # what BaseAgent does
        capture_output=True, text=True, env=env, timeout=180,
    )
    assert r.returncode == 0, f"script cannot build its entity table as the agent runs it:\n{r.stderr[-2000:]}"
    assert "OK" in r.stdout


def test_entity_table_failure_is_not_swallowed():
    """The loader must not be wrapped in a degrade-to-empty except.

    `except Exception: ENTITIES = {}` turns a hard misconfiguration into one
    line of stdout and an exit code of 0 — the renamer then names every
    document Unknown, or defers to Gemini, and the supervisor grades it
    success.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"try:\s*\n\s+ENTITIES.*?=\s*_load_entities\(\)", src, re.S)
    assert m is None, "the entity loader is wrapped in a try/except that hides its failure"


def test_separator_variance_does_not_defeat_a_match(rw):
    """re.escape makes a pattern's space literal. Both inputs to _matches vary:
    OCR wraps a name across a line or doubles a column gap, and an LLM returns
    whatever punctuation it read. A parent-billed invoice was filed under the
    model's raw words instead of the canonical token for exactly this.

    Variants are DERIVED from the configured company name — a literal here
    would both hardcode tenant identity into tracked source and stop testing
    this tenant the moment the name changed."""
    base = rw.PARENT_PATTERNS[0].title()
    head, _, tail = base.partition(" ")
    for variant in (base.replace(" ", "  ", 1), f"{head}-{tail}",
                    base.replace(" ", "\n", 1), base.upper().replace(" ", ", ", 1)):
        assert rw._canonical_entity(variant) == rw.PARENT_ENTITY, \
            f"{variant!r} did not resolve to the parent company"
    for _id, rec in _entity_records():
        expected = rw.detect_entity(rec["legal_name"].upper())
        wrapped = rec["legal_name"].replace(" ", "\n", 1)
        assert rw._canonical_entity(wrapped) == expected, \
            f"line-wrapped {rec['legal_name']!r} -> {rw._canonical_entity(wrapped)!r}"


def test_flexible_separator_still_refuses_a_mid_word_match(rw):
    """The loosened separator must not loosen the boundary."""
    assert not rw._matches("STATEMENT DATED MAR 2 2026", "AR 2")
    assert not rw._matches("TRANSHAFTERING", "RIVERTON")
    assert rw._matches("EX-9 SOLAR LLC", "EX 9")


def test_canonical_entity_handles_a_separatorless_answer(rw):
    """A model answer with no separators at all must still land on the
    canonical token. _matches cannot do this (it requires a boundary between
    tokens, which is what keeps "PR 1" out of "APR 1"), so _canonical_entity
    does a squashed second pass over what it knows is a short NAME rather than
    a page of text."""
    squashed_parent = re.sub(r"[^A-Za-z0-9]", "", rw.PARENT_PATTERNS[0].title())
    assert rw._canonical_entity(squashed_parent) == rw.PARENT_ENTITY
    for _id, rec in _entity_records():
        expected = rw.detect_entity(rec["legal_name"].upper())
        squashed = re.sub(r"[^A-Za-z0-9]", "", rec["legal_name"])
        assert rw._canonical_entity(squashed) == expected, \
            f"{squashed!r} -> {rw._canonical_entity(squashed)!r}, expected {expected!r}"


def test_squashed_pass_still_rejects_an_unconfigured_name(rw):
    assert rw._canonical_entity("SomeVendorNobodyConfiguredInc") == ""
    assert rw._canonical_entity("") == ""


def test_parent_result_still_triggers_the_vision_fallback():
    """A parent-company match is the fallback answer, not a confident one.

    Every SPV document carries "c/o <parent>" in its remit-to block, so the
    parent is what detect_entity returns when the SPV's own name is
    unmatchable — and on a scan it often is (Tesseract renders "Lakeside CC Solar
    LLC" as "LAKESLDE CC S0LAR LLC", which the boundary check rightly refuses).
    If the trigger treats that as resolved, the merge that would have corrected
    it never runs, and an SPV lease invoice is filed under the parent while the
    run looks perfect.
    """
    src = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"if \(?(.+?)\):\n\s+g = _gemini_extract_fields", src, re.S)
    assert m, "Gemini fallback trigger not found"
    cond = " ".join(m.group(1).split())
    assert "entity == PARENT_ENTITY" in cond, cond
