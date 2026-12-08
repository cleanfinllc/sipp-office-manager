"""Statement archive migration (OPEN_WORK item 6): dry-run audit semantics.

The migration derives every name from extracted text using the production
renamer's own functions, proposes renames, and never touches a file whose
target is contested. These tests pin the classification rules with a fake
store — no Drive, no credentials.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "bank-downloader" / "scripts" / "migrate-statement-names.py"


@pytest.fixture(scope="module")
def mig():
    spec = importlib.util.spec_from_file_location("_migrate_statements", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_migrate_statements"] = mod
    spec.loader.exec_module(mod)
    return mod


# ── Real statement text that caused the 2026-08-07 mislabelling ─────────────
# Abridged from the actual PDFs. Both contain the trap: a transaction line that
# names ANOTHER account (and another entity) than the account holder.

LAKESIDE_4855 = """Account Type Account Number Ending Balance BUSINESS LOW COST
CHECKING XXXXXX4855 $15,300.10
Deposits Date Description Amount 03/18/2024 TRANSFER FROM DDA 4890 $21,500.00
Other Debits Date Description Amount 03/21/2024 Transfer To 201173285 $2,000.00
03/28/2024 Transfer To 201173285 $5,000.00
LAKESIDE SD SOLAR LLC INVERTER INCENTIVES 100 EXAMPLE ST STE 200 SEASIDE CA
Statement Ending 03/29/2024
LAKESIDE SD SOLAR LLC Page 1 of 2 Account Number: XXXXXX4855
LAKESIDE SD SOLAR LLC XXXXXX4855 Statement Ending 03/29/2024 Page 2 of 2
"""


def test_declared_account_ignores_a_transfer_destination(mig):
    """`Transfer To 201173285` must NOT make a Lakeside SD statement resolve to
    Maplewood's account. Read the DECLARED account, never a mentioned one — this
    is the bug that mislabelled ~25 statements on 2026-08-07."""
    assert mig.declared_account(LAKESIDE_4855) == "XXXXXX4855"
    # The old mention-based scan would happily find 3285 anywhere in the text
    assert "201173285" in LAKESIDE_4855


def test_dominant_entity_prefers_the_holder_over_a_counterparty(mig):
    """A Parent Holdings statement whose transactions read `PAYINVOICE BPCT LLC`
    must not resolve to Bayport Port. The holder repeats in page headers;
    a counterparty appears once."""
    text = ("PARENT HOLDINGS LLC Page 1 Account Number: 5553229\n"
            "04/03/2026 PAYINVOICE BPCT LLC RMR* IV* 61000042*\n"
            "PARENT HOLDINGS LLC 5553229 Statement Ending 10/31/2025 Page 2\n")

    class Ent:
        @staticmethod
        def known(): return [("Bayport Port Solar LLC", "BayportPortSolar"),
                             ("Parent Holdings LLC", "ParentHoldings")]
    import unittest.mock as m
    with m.patch.object(mig._ren, "_known_entities", Ent.known), \
         m.patch.object(mig._ren, "_parent_company", lambda: ""):
        assert mig.dominant_entity(text) == "ParentHoldings"


# Real NBKC text. The holder is Parent Holdings; FAIRHAVEN SOLAR LLC appears in a
# single transaction line. The old entity_from_text() skipped the parent company
# and returned the first SPV it saw — so this statement was named FairhavenSolar.
NBKC_PARENT = """STATEMENT SUMMARY Business Account-XXX3229
PARENT HOLDINGS LLC
100 EXAMPLE PLACE SUITE 200
Business Account-XXX3229
Account Holder: Parent Holdings LLC
10/01 FAIRHAVEN SOLAR LLC C/O PARENT HOLDINGS LLC $120,000.00
Business Account-XXX3229
"""


def test_nbkc_business_account_form_is_a_declaration(mig):
    """NBKC prints 'Business Account-XXX3229', never 'Account Number:'. Without
    this form every readable NBKC statement would strand as UNPARSEABLE."""
    assert mig.declared_account(NBKC_PARENT) == "XXX3229"


def test_account_holder_line_beats_a_transaction_mention(mig, monkeypatch):
    """'Account Holder: <parent> LLC' is an explicit declaration and must win
    over FAIRHAVEN SOLAR LLC appearing in a transaction line.

    The parent name is patched rather than read from company-profile.json —
    the rule under test is declaration-beats-mention, not the tenant's
    identity, and hardcoding the real name made this pass for one deployment
    only (and put it in the repo)."""
    monkeypatch.setattr(mig._ren, "_parent_company", lambda: "Parent Holdings LLC")
    monkeypatch.setattr(mig._ren, "_known_entities",
                        lambda: [("Fairhaven Solar LLC", "FairhavenSolar"),
                                 ("Parent Holdings LLC", "ParentHoldings")])
    assert mig.declared_holder(NBKC_PARENT) == "ParentHoldings"
    assert mig.dominant_entity(NBKC_PARENT) == "ParentHoldings"


# The real 2026-05-27 incident: Maplewood's March-2025 escrow statement declared
# `Account Number: XXXXXX3376` and was addressed to the escrow trustee, but a
# transaction line `TRANSFER TO DDA 3285 PER CLIENTS REQUEST` made find_account()
# match the bare key `3285`. It was filed under the operating x3285 folder as
# XXXXXX3285 for ten weeks, and the escrow folder was missing its March statement.
MAPLEWOOD_ESCROW = """SUNWEST BANK FBO MAPLEWOOD AVE SOLAR LLC ATTN LOAN SERVICING
Account Number: XXXXXX3376
03/05/2025 TRANSFER TO DDA 3285 PER CLIENTS REQUEST $95,000.00
SUNWEST BANK FBO MAPLEWOOD AVE SOLAR LLC XXXXXX3376
"""


def test_maplewood_escrow_declares_3376_not_the_3285_transfer(mig):
    """The escrow statement must resolve to XXXXXX3376 — the declared account —
    never to 3285 mentioned in a transfer description. This is the exact
    transaction the production renamer mislabelled on 2026-05-27.

    ACCOUNT_MAP is stubbed — with the bare `3285` trap key present — so the
    test is valid for any tenant config (sanitized template included)."""
    import unittest.mock as m

    assert "TRANSFER TO DDA 3285 PER CLIENTS REQUEST" in MAPLEWOOD_ESCROW
    assert mig.declared_account(MAPLEWOOD_ESCROW) == "XXXXXX3376"
    with m.patch.object(mig._ren, "ACCOUNT_MAP", {
        "XXXXXX3376": ("SunWestBank", "MaplewoodAveSolar", "XXXXXX3376",
                       "Stmts/Escrow Account - x3376"),
        "3285": ("SunWestBank", "MaplewoodAveSolar", "XXXXXX3285",
                 "Stmts/Operating Account - x3285"),
    }):
        bank, _entity, acct, _dir = mig.account_from_declaration(MAPLEWOOD_ESCROW)
    assert bank is not None          # the declared account resolves
    assert acct == "XXXXXX3376"      # and never the mention 3285


def test_maplewood_escrow_dominant_entity_is_maplewood(mig):
    """'SUNWEST BANK FBO MAPLEWOOD AVE SOLAR LLC' repeats in the address block
    and the page refers to XXXXXX3376; nothing names another project company, so
    the holder must win even though the parent (C/O) is absent here."""
    import unittest.mock as m

    class Ent:
        @staticmethod
        def known(): return [("Maplewood Ave Solar LLC", "MaplewoodAveSolar"),
                             ("Parent Holdings LLC", "ParentHoldings")]
    with m.patch.object(mig._ren, "_known_entities", Ent.known), \
         m.patch.object(mig._ren, "_parent_company", lambda: "Parent Holdings LLC"):
        # The transfer line mentions `3285` (an account, not an entity) and the
        # address names the escrow holder — dominant_entity must not be swayed.
        assert mig.dominant_entity(MAPLEWOOD_ESCROW) == "MaplewoodAveSolar"


class FakeStore:
    """Serves canned extracted-text via a patched extract_text."""
    def __init__(self, texts: dict[str, str]):
        self.texts = texts          # path -> text
        self.renamed: list = []
        self.deleted: list = []

    def download_to_temp(self, path):
        import tempfile
        fd, name = tempfile.mkstemp(suffix=".pdf")
        Path(name).write_text(self.texts[path])   # content only matters to the patch
        import os
        os.close(fd)
        # smuggle the path so the patched extract_text can look it up
        self._last = path
        return Path(name)


def _analyze(mig, monkeypatch, texts: dict[str, str]) -> list[dict]:
    store = FakeStore(texts)
    monkeypatch.setattr(mig, "extract_text", lambda p: store.texts[store._last])
    # Deterministic derivation: bank/entity/account/period faked from the text.
    # The configured entity is returned as the document entity too, so the
    # cross-check passes and these tests exercise collision logic, not derivation.
    monkeypatch.setattr(mig, "account_from_declaration",
                        lambda t: ("FMBank", t.split("|")[1] or None,
                                   t.split("|")[0], "Stmts/A"))
    monkeypatch.setattr(mig, "dominant_entity", lambda t: t.split("|")[1] or None)
    monkeypatch.setattr(
        mig, "find_period",
        lambda t: tuple(t.split("|")[2].split()) if t.split("|")[2] else (None, None))
    records = []
    for path, _ in texts.items():
        entry = {"path": path, "name": path.rsplit("/", 1)[1], "size": 1, "modified": "m"}
        records.append(mig.analyze_file(store, entry, cache={}))
    mig.resolve_collisions(records)
    return records


def test_month_shift_is_corrected_from_text(mig, monkeypatch):
    """The F&M month-shift: a file named March whose text says February must
    propose the February name — the text, never the filename, is the truth."""
    recs = _analyze(mig, monkeypatch, {
        "Stmts/A/FMBank_BankStatement_Ent_111_March_2026.pdf": "111|Ent|February 2026",
    })
    assert recs[0]["status"] == "RENAME"
    assert recs[0]["canonical"] == "FMBank_BankStatement_Ent_111_February_2026.pdf"


def test_already_canonical_is_ok(mig, monkeypatch):
    recs = _analyze(mig, monkeypatch, {
        "Stmts/A/FMBank_BankStatement_Ent_111_March_2026.pdf": "111|Ent|March 2026",
    })
    assert recs[0]["status"] == "OK"


def test_identical_text_on_same_target_is_duplicate_never_deleted(mig, monkeypatch):
    """A _2 copy with the SAME text as the canonical holder is a redundant copy
    — reported as DUPLICATE, and execute_renames must not touch it."""
    same = "111|Ent|March 2026"
    recs = _analyze(mig, monkeypatch, {
        "Stmts/A/FMBank_BankStatement_Ent_111_March_2026.pdf": same,
        "Stmts/A/FMBank_BankStatement_Ent_111_March_2026_2.pdf": same,
    })
    by_name = {r["name"]: r for r in recs}
    assert by_name["FMBank_BankStatement_Ent_111_March_2026.pdf"]["status"] == "OK"
    assert by_name["FMBank_BankStatement_Ent_111_March_2026_2.pdf"]["status"] == "DUPLICATE"


def test_different_text_on_same_target_is_conflict(mig, monkeypatch):
    """Two genuinely different documents proposing one name is a human decision
    — the exact March-2026 situation before the periods were understood."""
    recs = _analyze(mig, monkeypatch, {
        "Stmts/A/legacy_a.pdf": "111|Ent|March 2026|balance 100",
        "Stmts/A/legacy_b.pdf": "111|Ent|March 2026|balance 999",
    })
    statuses = sorted(r["status"] for r in recs)
    assert statuses == ["CONFLICT", "RENAME"]


def test_unparseable_and_unreadable_are_left_for_humans(mig, monkeypatch):
    recs = _analyze(mig, monkeypatch, {
        "Stmts/A/mystery.pdf": "111|Ent|",     # no period derivable
        "Stmts/A/blank.pdf": "   ",            # no text at all → UNREADABLE
    })
    by_name = {r["name"]: r for r in recs}
    assert by_name["mystery.pdf"]["status"] == "UNPARSEABLE"
    assert by_name["blank.pdf"]["status"] == "UNREADABLE"


def test_rename_into_a_name_kept_by_a_duplicate_is_blocked(mig, monkeypatch):
    """Seen live on Fairhaven x1333: February_2026.pdf is a re-render of January
    (→ DUPLICATE, stays put), so March_2026.pdf → February_2026.pdf would have
    created a SECOND February file beside it. That rename must be BLOCKED until
    the occupying duplicate is resolved — never executed into ambiguity."""
    jan_text = "444|Ent|January 2026|no activity"
    recs = _analyze(mig, monkeypatch, {
        "Stmts/A/FMBank_BankStatement_Ent_444_January_2026.pdf": jan_text,
        "Stmts/A/FMBank_BankStatement_Ent_444_February_2026.pdf": jan_text,
        "Stmts/A/FMBank_BankStatement_Ent_444_March_2026.pdf":
            "444|Ent|February 2026|feb cycle",
    })
    by_name = {r["name"]: r for r in recs}
    assert by_name["FMBank_BankStatement_Ent_444_January_2026.pdf"]["status"] == "OK"
    assert by_name["FMBank_BankStatement_Ent_444_February_2026.pdf"]["status"] == "DUPLICATE"
    assert by_name["FMBank_BankStatement_Ent_444_March_2026.pdf"]["status"] == "BLOCKED"


def test_entity_disagreeing_with_the_account_is_flagged_not_renamed(mig, monkeypatch):
    """If the document reads as one entity but the declared account is
    configured to another, one of the two readings is wrong. Renaming on a
    coin-flip is how a Lakeside SD statement got Maplewood's account number —
    flag it instead."""
    store = FakeStore({"Stmts/A/x.pdf": "t"})
    monkeypatch.setattr(mig, "extract_text", lambda p: "t")
    monkeypatch.setattr(mig, "account_from_declaration",
                        lambda t: ("SWB", "MaplewoodAveSolar", "XXXXXX3285", "Stmts/A"))
    monkeypatch.setattr(mig, "dominant_entity", lambda t: "LakesideSDSolar")
    monkeypatch.setattr(mig, "find_period", lambda t: ("March", "2024"))
    rec = mig.analyze_file(store, {"path": "Stmts/A/x.pdf", "name": "x.pdf",
                                   "size": 1, "modified": "m"}, cache={})
    assert rec["status"] == "AMBIGUOUS"
    assert "configured to 'MaplewoodAveSolar'" in rec["reason"]


def test_filename_account_contradicting_the_document_is_flagged(mig, monkeypatch):
    """The original filename naming XXXXXX4876 while the document declares
    XXXXXX4855 means the derivation is unsafe — the 2026-08-07 run produced
    exactly this shape 13 times."""
    store = FakeStore({"Stmts/A/united_XXXXXX4876_2024.pdf": "t"})
    monkeypatch.setattr(mig, "extract_text", lambda p: "t")
    monkeypatch.setattr(mig, "account_from_declaration",
                        lambda t: ("SWB", "LakesideSDSolar", "XXXXXX4855", "Stmts/A"))
    monkeypatch.setattr(mig, "dominant_entity", lambda t: "LakesideSDSolar")
    monkeypatch.setattr(mig, "find_period", lambda t: ("May", "2024"))
    rec = mig.analyze_file(store, {"path": "Stmts/A/united_XXXXXX4876_2024.pdf",
                                   "name": "united_XXXXXX4876_2024.pdf",
                                   "size": 1, "modified": "m"}, cache={})
    assert rec["status"] == "AMBIGUOUS"
    assert "4876" in rec["reason"] and "XXXXXX4855" in rec["reason"]


def test_ids_are_bound_before_any_rename_so_chains_are_safe(mig):
    """The month-shift renames form a chain (Feb→Jan, Mar→Feb, Mar_2→Mar), so
    after the first rename two files share a name. Drive allows that and
    resolves by name to an arbitrary `files[0]` — resolving ids up front against
    the pre-migration state is what stops the March statement being stamped
    January. Renames must go out by id, never by path."""
    class Svc:
        def __init__(self): self.updates = []
        def files(self): return self
        def list(self, **kw):
            self.q = kw["q"]
            return self
        def update(self, fileId=None, body=None, **kw):
            self.updates.append((fileId, body["name"]))
            return self
        def execute(self):
            if getattr(self, "q", None):
                name = self.q.split("name='")[1].split("'")[0]
                self.q = None
                return {"files": [{"id": f"id-of-{name}"}]}
            return {}

    class Store:
        def __init__(self): self._svc = Svc()
        def _resolve(self, folder): return "folder-id"
        def _list_kwargs(self): return {}

    store = Store()
    records = [
        {"status": "RENAME", "path": "F/feb.pdf", "name": "feb.pdf",
         "canonical": "jan.pdf", "target": "F/jan.pdf"},
        {"status": "RENAME", "path": "F/mar.pdf", "name": "mar.pdf",
         "canonical": "feb.pdf", "target": "F/feb.pdf"},
    ]
    mig._resolve_ids_upfront(store, records)
    assert records[0]["file_id"] == "id-of-feb.pdf"
    assert records[1]["file_id"] == "id-of-mar.pdf"

    mig.execute_renames(store, records)
    # Each file id got exactly the name its own record specified — no crossover
    assert store._svc.updates == [("id-of-feb.pdf", "jan.pdf"),
                                  ("id-of-mar.pdf", "feb.pdf")]


def test_already_ambiguous_name_is_blocked_not_guessed(mig):
    """Two files already sharing one name before we start: we cannot tell which
    document the audit record describes, so refuse rather than pick one."""
    class Svc:
        def files(self): return self
        def list(self, **kw): return self
        def execute(self): return {"files": [{"id": "a"}, {"id": "b"}]}

    class Store:
        def __init__(self): self._svc = Svc()
        def _resolve(self, f): return "fid"
        def _list_kwargs(self): return {}

    records = [{"status": "RENAME", "path": "F/dup.pdf", "name": "dup.pdf",
                "canonical": "x.pdf", "target": "F/x.pdf"}]
    mig._resolve_ids_upfront(Store(), records)
    assert records[0]["status"] == "BLOCKED"
    assert "share this name" in records[0]["reason"]
    assert "file_id" not in records[0]


def test_execute_touches_only_rename_records(mig):
    """DUPLICATE / CONFLICT / UNPARSEABLE / OK must never be executed, and the
    fallback path verifies the copy landed before deleting the original."""
    calls = []

    class Store:
        def read_bytes(self, p):  calls.append(("read", p));  return b"x"
        def write_bytes(self, p, d): calls.append(("write", p))
        def exists(self, p): calls.append(("exists", p)); return True
        def delete(self, p): calls.append(("delete", p))

    records = [
        {"status": "OK", "path": "a", "name": "a", "canonical": "a", "target": "a"},
        {"status": "DUPLICATE", "path": "b", "name": "b", "canonical": "c", "target": "c"},
        {"status": "CONFLICT", "path": "d", "name": "d", "canonical": "c", "target": "c"},
        {"status": "RENAME", "path": "e/old.pdf", "name": "old.pdf",
         "canonical": "new.pdf", "target": "e/new.pdf"},
    ]
    mig.execute_renames(Store(), records)
    touched = {p for _, p in calls}
    assert touched == {"e/old.pdf", "e/new.pdf"}
    assert records[3]["executed"] is True
    # copy → verify → delete, in that order
    ops = [op for op, _ in calls]
    assert ops == ["read", "write", "exists", "delete"]


def test_case_only_name_collisions_are_flagged_never_analysed(mig):
    """Drive allows two files whose names differ only by case, but its
    `name='...'` query folds case — so reading one BY PATH can return the other.
    Live proof: the Maplewood escrow folder held SunWestBank_..._January_2026.pdf
    (342 KB, born-digital) and SunwestBank_..._January_2026.pdf (1.0 MB,
    image-only scan). Analysing the second read the FIRST one's bytes, they
    compared as "identical text", and the scan was proposed for deletion as a
    redundant copy. It is a distinct document."""
    files = [
        {"name": "SunWestBank_x3376_January_2026.pdf"},
        {"name": "SunwestBank_x3376_January_2026.pdf"},
        {"name": "unrelated.pdf"},
    ]
    hits = mig.case_collisions(files)
    assert hits == {"SunWestBank_x3376_January_2026.pdf",
                    "SunwestBank_x3376_January_2026.pdf"}
    assert "unrelated.pdf" not in hits


def test_a_colliding_file_is_never_downloaded(mig):
    """A flagged file must short-circuit to AMBIGUOUS before any read — the
    whole point is that its bytes cannot be fetched by path."""
    class Boom:
        def download_to_temp(self, p):
            raise AssertionError("must not read a case-colliding file by path")

    entry = {"path": "F/SunwestBank_x.pdf", "name": "SunwestBank_x.pdf",
             "size": 1, "modified": "m"}
    rec = mig.analyze_file(Boom(), entry, cache={},
                           ambiguous_names={"SunwestBank_x.pdf"})
    assert rec["status"] == "AMBIGUOUS"
    assert "capitalisation" in rec["reason"]
