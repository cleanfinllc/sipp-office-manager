"""An unconfigured bank is a skip, not a crash.

`download-statements.py` fell back to `getpass.getpass()` whenever a bank's
master-password env var was unset. The dashboard runs the agent as a subprocess
with no stdin, so that raised EOFError — which aborted the remaining banks
*after* SunWest had already downloaded and filed five statements. Run #1032
exited rc=0 with its work done and was still reviewed as a HIGH-risk failure,
because the traceback was the loudest thing in the log.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "bank-downloader" / "scripts" / "download-statements.py"


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    """The script, executed against the tracked sanitized bank-config example
    (tests/unit/conftest.py) — never the gitignored tenant file."""
    return download_statements_loader("_download_statements")


class _NotATty:
    def isatty(self):
        return False


class _IsATty:
    def isatty(self):
        return True


def test_env_var_is_used_when_set(ds, monkeypatch):
    monkeypatch.setenv("TEST_BANK_PWD", "s3cret")
    assert ds._master_password("TEST_BANK_PWD", "TestBank") == "s3cret"


def test_no_tty_returns_none_instead_of_prompting(ds, monkeypatch, capsys):
    """The actual regression: never call getpass without a terminal."""
    monkeypatch.delenv("TEST_BANK_PWD", raising=False)
    monkeypatch.setattr(sys, "stdin", _NotATty())

    def _boom(*a, **k):
        raise AssertionError("getpass called with no tty — this is the EOFError path")
    monkeypatch.setattr(ds.getpass, "getpass", _boom)

    assert ds._master_password("TEST_BANK_PWD", "TestBank") is None
    out = capsys.readouterr().out
    assert "skipped" in out
    assert "TEST_BANK_PWD" in out, "the message must name the variable to set"


def test_absent_stdin_is_also_handled(ds, monkeypatch):
    """Some runners replace sys.stdin with None outright."""
    monkeypatch.delenv("TEST_BANK_PWD", raising=False)
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(ds.getpass, "getpass",
                        lambda *a, **k: pytest.fail("prompted with no stdin"))
    assert ds._master_password("TEST_BANK_PWD", "TestBank") is None


def test_interactive_terminal_still_prompts(ds, monkeypatch):
    """A human at a terminal must keep the prompt — this is how the encrypted
    credentials are used day to day."""
    monkeypatch.delenv("TEST_BANK_PWD", raising=False)
    monkeypatch.setattr(sys, "stdin", _IsATty())
    monkeypatch.setattr(ds.getpass, "getpass", lambda prompt="": "typed-by-human")
    assert ds._master_password("TEST_BANK_PWD", "TestBank") == "typed-by-human"


def test_no_loader_calls_getpass_directly(ds):
    """All four banks must route through the helper, or the next one added
    reintroduces the crash."""
    import re
    src = SCRIPT.read_text()
    # Match actual calls, not the docstring that explains the history.
    calls = re.findall(r"^\s*(?:return\s+|\w+\s*=\s*)getpass\.getpass\(", src, re.M)
    assert len(calls) == 1, (
        f"{len(calls)} direct getpass calls — every bank must route through "
        "_master_password() or the EOFError crash comes back"
    )


def test_every_bank_bails_out_when_unavailable(ds):
    """A None password must return early rather than reaching `master.encode()`,
    which would surface as 'Wrong master password' and point at the wrong fix."""
    src = SCRIPT.read_text()
    assert src.count("if master is None:\n        return None") == 4


# ── A closed browser window is a skip, not a traceback ──────────────────────

def test_browser_closed_is_recognised(ds):
    from playwright.sync_api import Error as PWError
    assert ds._browser_was_closed(
        PWError("Target page, context or browser has been closed"))
    assert ds._browser_was_closed(Exception("Target closed"))
    assert not ds._browser_was_closed(Exception("net::ERR_CONNECTION_REFUSED"))


def test_manual_login_waits_handle_a_closed_window(ds):
    """Manual login blocks for minutes so a human can do MFA. Closing the window
    instead raises a generic Playwright Error, which escaped `except PWTimeout`
    and became an unhandled traceback — run #1033 went HIGH-risk on it after
    already filing six statements."""
    src = SCRIPT.read_text()
    assert src.count("_browser_was_closed(exc)") == 3, (
        "all three manual-login waits (F&M, Bluevine, NBKC) must treat a closed "
        "window as a skip"
    )
    # A genuine error must still propagate — this must not become a blanket catch.
    assert src.count("            raise") + src.count("                raise") >= 3


# ── Re-runs must not duplicate statements ───────────────────────────────────

RENAMER = ROOT / "modules" / "bank-downloader" / "scripts" / "rename-statements.py"


def test_already_filed_statement_is_skipped_not_duplicated():
    """The filename encodes bank + entity + account + month, so a file already
    at that path IS this statement. Routing through safe_dest() appended
    _2, _3, … so every re-run duplicated everything already filed — run #1033
    re-filed all five SunWest statements as ..._July_2026_2.pdf."""
    src = RENAMER.read_text()
    # The existing copy may still carry the pre-2026-10-21 label; either way the
    # new upload is compared against it, never filed beside it.
    # Drive calls go through _drive_call (retries; 2026-10-21 transient 500).
    assert 'existing_rel = dest_rel if _drive_call("exists", store.exists, dest_rel)' in src
    assert 'legacy_rel if _drive_call("exists", store.exists, legacy_rel)' in src
    assert "if existing_rel:" in src
    assert "already filed" in src
    assert "ALREADY_FILED" in src
    import re
    # The helper may still exist for other callers; what must be gone is the
    # statement path routing THROUGH it, which is what created the _2 copies.
    assert not re.search(r"dest_rel\s*=\s*safe_dest\(", src), (
        "statements must not go through safe_dest() — that is what created the "
        "_2 duplicates"
    )


def test_duplicates_are_counted_apart_from_skips():
    """A duplicate needs no human action; lumping it into `skipped` would print
    'rename them manually' for correctly-filed files."""
    src = RENAMER.read_text()
    assert "Already filed" in src
    assert "duplicates += 1" in src


# ── Re-issued statements are never silently discarded ───────────────────────

def test_duplicate_detection_compares_extracted_text_not_just_name():
    """The name alone cannot distinguish 'already filed' from 're-issued':
    F&M re-renders the PDF on every download, so an identical statement has
    different bytes and the identical name. The dedup must compare
    sha256(extracted_text) — the one-off cleanup grouped six identical renders
    as one statement while correctly separating the March pair."""
    src = RENAMER.read_text()
    assert "hashlib" in src
    assert "sha256" in src
    assert "extract_text" in src
    # The comparison must read the EXISTING file from the store, not just the
    # name of the new one.
    assert '_drive_call("download", store.download_to_temp, existing_rel)' in src
    assert "_text_hash(existing_text) == _text_hash(text)" in src


def test_reissue_is_parked_not_deleted():
    """Same name, different text → a re-issue. Never silently dropped, never
    auto-deleted — parked under staging/_Reissued/ for a human, leaving the
    already-filed copy on Drive untouched."""
    src = RENAMER.read_text()
    assert "REISSUED" in src
    assert "_Reissued" in src
    assert "_revised.pdf" in src
    # The filed copy must not be touched
    assert "pdf_path.replace(revised)" in src
    assert "already filed" in src
    # The summary must count re-issues apart from duplicates and skips
    assert "Re-issue held" in src
    assert "reissued += 1" in src


def test_unreadable_existing_file_is_parked_not_deleted():
    """If the already-filed copy cannot be read (scanned image), a duplicate
    cannot be confirmed — deleting the new file would risk losing the only
    remaining copy. Park it instead."""
    src = RENAMER.read_text()
    assert "existing_text" in src
    # The identical-text branch requires non-empty existing text
    assert "existing_text and _text_hash(existing_text)" in src


# ── The statement names the project company, not the config ────────────────

@pytest.fixture(scope="module")
def rs():
    import importlib.util
    p = ROOT / "modules" / "bank-downloader" / "scripts" / "rename-statements.py"
    spec = importlib.util.spec_from_file_location("_rename_statements", p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_rename_statements"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_entity_comes_from_the_statement(rs, monkeypatch):
    """The entity used to come from bank-config.json keyed on account number, so
    the filename tracked a config label rather than the document. When the
    configured name changed, the same account and month produced two different
    filenames — four April-2026 statements were filed as 'PineHollowSolar'
    while the statement said PINE HOLLOW GRANGE SOLAR LLC — and nothing
    detected them as duplicates because the names genuinely differed."""
    # Synthetic entities: the rule under test is "the statement decides", not
    # which LLCs this tenant has configured.
    monkeypatch.setattr(rs, "_known_entities", lambda: [
        ("Pine Hollow Grange Solar LLC", "PineHollowGrangeSolar"),
        ("Pine Hollow Solar LLC", "PineHollowSolar")])
    label = rs.dominant_entity(
        "PINE HOLLOW GRANGE SOLAR LLC\n100 EXAMPLE ST\nC/O PARENT HOLDINGS LLC")
    assert label == "PineHollowGrangeSolar"


def test_longest_entity_name_wins(rs):
    """A shorter configured name must not shadow a longer one it prefixes."""
    names = [legal for legal, _ in rs._known_entities()]
    assert names == sorted(names, key=len, reverse=True)


def test_parent_company_loses_to_a_project_company(rs, monkeypatch):
    """Every statement carries 'C/O <parent> LLC'. The parent may only win on
    its own accounts, where no project company is named.

    The parent name is patched rather than taken from company-profile.json:
    this test is about the precedence rule, not about who the tenant is, and
    reading the real name both leaked it into the repo and made the test pass
    only for one deployment."""
    monkeypatch.setattr(rs, "_parent_company", lambda: "Parent Holdings LLC")
    monkeypatch.setattr(rs, "_known_entities",
                        lambda: [("Fairhaven Solar LLC", "FairhavenSolar"),
                                 ("Parent Holdings LLC", "ParentHoldings")])
    assert rs.dominant_entity(
        "FAIRHAVEN SOLAR LLC\nC/O PARENT HOLDINGS LLC") == "FairhavenSolar"
    assert rs.dominant_entity(
        "PARENT HOLDINGS LLC\n100 EXAMPLE ST STE 200") == "ParentHoldings"


def test_unknown_company_is_not_invented(rs):
    """Matching is restricted to configured entities — a stray capitalised line
    must not become a filename label."""
    assert rs.dominant_entity("SOME UNKNOWN COMPANY LLC\n123 MAIN ST") is None


def test_declaration_based_renamer_never_matches_a_mention(rs, monkeypatch):
    """The production renamer must read the DECLARED account, never a
    transaction line. This is OPEN_WORK item 6b: find_account() substring-
    matched the bare 4-digit key `3285` inside `Transfer To 201173285`, so
    Maplewood's escrow statement (declared XXXXXX3376) was filed as XXXXXX3285
    under the operating folder for ten weeks.

    ACCOUNT_MAP is stubbed — with the bare `3285` trap key present — so the
    test is valid for any tenant config (sanitized template included) and
    proves the resolver picks the declaration even when the mentioned account
    exists in the map."""
    monkeypatch.setattr(rs, "ACCOUNT_MAP", {
        "XXXXXX3376": ("SunWestBank", "MaplewoodAveSolar", "XXXXXX3376",
                       "Stmts/Escrow Account - x3376"),
        "3285": ("SunWestBank", "MaplewoodAveSolar", "XXXXXX3285",
                 "Stmts/Operating Account - x3285"),
    })
    text = (
        "SUNWEST BANK FBO MAPLEWOOD AVE SOLAR LLC ATTN LOAN SERVICING\n"
        "Account Number: XXXXXX3376\n"
        "03/05/2025 TRANSFER TO DDA 3285 PER CLIENTS REQUEST $95,000.00\n"
        "SUNWEST BANK FBO MAPLEWOOD AVE SOLAR LLC XXXXXX3376\n"
    )
    assert rs.declared_account(text) == "XXXXXX3376"
    assert "3285" in text   # the trap is present — in the text AND in the map
    # The account must resolve through the DECLARED number, never the mention.
    bank, entity, acct_display, statements_dir = rs.account_from_declaration(text)
    assert acct_display == "XXXXXX3376"
    assert "3285" not in acct_display


def test_falls_back_to_the_config_label_loudly(rs):
    """When the statement names no configured entity the run must say so rather
    than silently filing under whatever the config happened to hold."""
    src = (ROOT / "modules" / "bank-downloader" / "scripts"
           / "rename-statements.py").read_text()
    assert "No configured entity named on the statement" in src
