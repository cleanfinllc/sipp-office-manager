"""A bank that needs a human is a named skip, not a failure — and not a 3-minute wait.

Three separate things went wrong around the same code (OPEN_WORK items 7 and 9):

1. Every manual-login fallback blocked for ``SW_MANUAL_TIMEOUT`` — three
   minutes — even on a scheduled run where nobody could possibly complete MFA.
   Four banks, twelve minutes of a cron job waiting for a person.
2. A bank whose portal is known to need a human was still attempted and still
   reported as a failure, so the supervisor flagged a run that did exactly what
   the config asked. A real regression then hides in that noise.
3. A selector timeout printed ``Locator.click: Timeout 8000ms exceeded`` and
   nothing about what the portal rendered — which is the only thing that lets
   someone write a replacement selector.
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
    return download_statements_loader("_download_statements_manual")


# ── Unattended detection ────────────────────────────────────────────────────

def test_scheduler_flag_marks_a_run_unattended(ds, monkeypatch):
    monkeypatch.setenv("SIPP_UNATTENDED", "1")
    assert ds._unattended() is True


def test_flag_can_force_attended_even_without_a_display(ds, monkeypatch):
    """An explicit 0 wins over the display heuristic — otherwise there is no way
    to run this by hand over a forwarded session."""
    monkeypatch.setenv("SIPP_UNATTENDED", "0")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert ds._unattended() is False


def test_a_display_with_no_flag_is_attended(ds, monkeypatch):
    """THE regression this must not reintroduce: the dashboard Launch button
    runs this agent with no stdin while a human watches the headed Chromium
    appear. Inferring 'no human' from stdin would break the normal path."""
    monkeypatch.delenv("SIPP_UNATTENDED", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")

    class _NoTty:
        def isatty(self):
            return False

    monkeypatch.setattr(sys, "stdin", _NoTty())
    assert ds._unattended() is False


def test_no_display_and_no_flag_is_unattended(ds, monkeypatch):
    monkeypatch.delenv("SIPP_UNATTENDED", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    if not sys.platform.startswith("linux"):
        pytest.skip("display heuristic is Linux-only")
    assert ds._unattended() is True


# ── The wait is skipped, not shortened ──────────────────────────────────────

def test_manual_login_is_skipped_immediately_when_unattended(ds, monkeypatch, capsys):
    monkeypatch.setenv("SIPP_UNATTENDED", "1")
    assert ds._skip_manual_login("SunWest") is True
    out = capsys.readouterr().out
    assert "SunWest" in out
    assert "unattended" in out
    assert str(ds.SW_MANUAL_TIMEOUT // 1000) in out, "say how long was NOT waited"


def test_manual_login_still_waits_when_a_human_is_there(ds, monkeypatch):
    monkeypatch.setenv("SIPP_UNATTENDED", "0")
    assert ds._skip_manual_login("SunWest") is False


def test_every_manual_login_wait_is_guarded():
    """All four (SunWest, F&M, Bluevine, NBKC) — one unguarded wait is still
    three minutes of an unattended run doing nothing."""
    src = SCRIPT.read_text()
    assert src.count("_skip_manual_login(") == 5, (
        "expected one definition plus four guarded waits; found "
        f"{src.count('_skip_manual_login(')} occurrences"
    )


def test_the_timeout_is_never_passed_as_zero():
    """Playwright reads timeout=0 as 'wait forever' — the exact opposite of the
    intent. The wait must be skipped, not shortened to nothing."""
    import re
    src = SCRIPT.read_text()
    assert not re.search(r"[(,]\s*timeout\s*=\s*0\b", src)


# ── manual_only is a decision, not a defect ─────────────────────────────────

def test_manual_only_reason_defaults_when_no_reason_given(ds):
    assert ds._manual_only_reason({"manual_only": True})
    assert ds._manual_only_reason({"manual_only": True, "manual_only_reason": "escrow"}) \
        == "escrow"


def test_a_bank_without_the_flag_is_not_manual_only(ds):
    assert ds._manual_only_reason({"name": "SunWest"}) is None
    assert ds._manual_only_reason({"manual_only": False}) is None


def test_manual_only_skip_is_reported_as_expected_not_as_a_failure():
    """The supervisor reviews this stdout. Runs #1032 and #1033 were both graded
    HIGH-risk for work they had actually completed, because the loudest thing in
    the log was a skip that read like an error."""
    src = SCRIPT.read_text()
    assert "manual-only" in src
    assert "not a failure" in src, (
        "the summary must say a configured skip is expected — otherwise the "
        "reviewing LLM has nothing to distinguish it from a real failure"
    )
    assert '"manual_only", manual_reason' in src, \
        "the skip must be recorded with its own outcome, not as 'failed'"


def test_manual_only_bank_is_still_attempted_when_a_human_is_present():
    """manual_only means 'needs a person', not 'never run'. With someone at the
    browser the portal is exactly as usable as before."""
    src = SCRIPT.read_text()
    assert "Attempting anyway: a human is present" in src


# ── Selector failures leave evidence ────────────────────────────────────────

def test_failure_capture_writes_a_screenshot_and_the_dom(ds, tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "DIAG_DIR", tmp_path / "_diagnostics")

    class _Page:
        url = "https://portal.example.com/statements"

        def screenshot(self, path, full_page=False):
            Path(path).write_bytes(b"\x89PNG fake")

        def content(self):
            return "<html><body><button>Download</button></body></html>"

    saved = ds._capture_failure(_Page(), "sunwest-3376-2026-07")
    names = sorted(p.name for p in saved)
    assert len(names) == 2, names
    assert names[0].endswith(".html") and names[1].endswith(".png")
    assert "sunwest-3376-2026-07" in names[0]
    html = next(p for p in saved if p.suffix == ".html").read_text()
    assert "Download" in html, "the DOM snapshot must be the actual page content"
    assert any((tmp_path / "_diagnostics").glob("*.url.txt")), "record where we were"


def test_failure_capture_never_replaces_the_real_error(ds, tmp_path, monkeypatch):
    """A diagnostic that raises would hide the failure it was added to explain."""
    monkeypatch.setattr(ds, "DIAG_DIR", tmp_path / "_diagnostics")

    class _DeadPage:
        @property
        def url(self):
            raise RuntimeError("Target page, context or browser has been closed")

        def screenshot(self, path, full_page=False):
            raise RuntimeError("Target closed")

        def content(self):
            raise RuntimeError("Target closed")

    assert ds._capture_failure(_DeadPage(), "nbkc-nav") == []


def test_every_selector_failure_path_captures_evidence():
    """SunWest per-account, Bluevine nav / year / download, NBKC nav / download,
    F&M download — the seven places item 7's failures were reported from."""
    src = SCRIPT.read_text()
    call_sites = src.count("_capture_failure(page,") - src.count("def _capture_failure(page,")
    # 8 since 2026-10-20: the SunWest automated-login timeout also captures
    # (the one failure that used to leave nothing behind). 9 since 2026-12-02:
    # a failed SunWest emailed verification code (core/bank_otp.py) captures
    # the challenge page, which has never been recorded.
    assert call_sites == 9, (
        f"found {call_sites} capture sites; every auto-download or navigation "
        "failure must leave evidence"
    )


# ── disabled / skip_auto mean the same thing in every account loop (Task 1.1) ─

class _RaisingPage:
    """Any locator call raises — proves the automation was never touched."""

    url = "https://portal.example/statements"

    def __init__(self):
        self.role_calls = []

    def get_by_role(self, role, name=None, **kw):
        self.role_calls.append((role, name))
        raise RuntimeError("locator must not be touched")

    def get_by_text(self, *a, **k):
        raise RuntimeError("locator must not be touched")

    def locator(self, *a, **k):
        raise RuntimeError("locator must not be touched")


def _pause_spy(ds, monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(ds, "pause", lambda *a, **k: calls.append(a))
    return calls


def test_account_skip_disabled_never_attempts(ds, monkeypatch, capsys):
    pauses = _pause_spy(ds, monkeypatch)
    outcome = ds._account_skip(
        {"entity": "EX 1 Solar LLC", "disabled": True,
         "disabled_reason": "account closed"},
        "x4566", "July", 2026,
    )
    assert outcome == "disabled"
    assert pauses == [], "a disabled account is never handed to a human"
    assert "account closed" in capsys.readouterr().out


def test_account_skip_skip_auto_asks_the_human_once(ds, monkeypatch, capsys):
    pauses = _pause_spy(ds, monkeypatch)
    outcome = ds._account_skip(
        {"entity": "Maplewood Ave Solar LLC", "skip_auto": True,
         "skip_auto_reason": "escrow needs review"},
        "XXXXXX3376", "July", 2026,
    )
    assert outcome == "manual"
    assert len(pauses) == 1
    out = capsys.readouterr().out
    assert "Skipping auto-download: escrow needs review" in out
    assert "XXXXXX3376" in pauses[0][0]


def test_account_skip_returns_none_for_an_ordinary_account(ds):
    assert ds._account_skip({"entity": "x"}, "x1234", "July", 2026) is None


def test_manual_step_is_false_when_absent_or_empty(ds):
    assert ds._manual_step({}, "nav") is False
    assert ds._manual_step({"manual_steps": []}, "nav") is False
    assert ds._manual_step({"manual_steps": ["nav"]}, "nav") is True
    assert ds._manual_step({"manual_steps": ["nav"]}, "year") is False


def test_bluevine_honours_skip_auto(ds, monkeypatch):
    pauses = _pause_spy(ds, monkeypatch)
    monkeypatch.setattr(ds, "_capture_failure", lambda *a, **k: [])
    page = _RaisingPage()
    accounts = [{"entity": "EX 1 Solar LLC", "acct_last4": "4566",
                 "skip_auto": True}]
    dl = ds.download_bluevine(page, accounts, 7, 2026, dry_run=False, first_run=False)
    assert dl == []
    assert any("x4566" in c[0] for c in pauses), pauses


def test_nbkc_honours_skip_auto(ds, monkeypatch):
    pauses = _pause_spy(ds, monkeypatch)
    monkeypatch.setattr(ds, "_capture_failure", lambda *a, **k: [])
    page = _RaisingPage()
    accounts = [{"entity": "Example Capital LLC", "acct": "5553229", "skip_auto": True}]
    dl = ds.download_nbkc(page, accounts, 7, 2026, dry_run=False, first_run=False)
    assert dl == []
    assert any("5553229" in c[0] for c in pauses), pauses


def test_fmbank_honours_skip_auto(ds, monkeypatch):
    pauses = _pause_spy(ds, monkeypatch)
    monkeypatch.setattr(ds, "_capture_failure", lambda *a, **k: [])
    monkeypatch.setattr(ds, "_fm_get_session", lambda page: {"cookies": {}, "userid": ""})
    monkeypatch.setattr(ds, "_fm_find_subtypes", lambda page: {})
    page = _RaisingPage()
    accounts = [{"entity": "Fairhaven Solar LLC", "acct": "5550001222",
                 "skip_auto": True}]
    dl = ds.download_fmbank(page, accounts, 7, 2026, dry_run=False, first_run=False)
    assert dl == []
    assert any("5550001222" in c[0] for c in pauses), pauses


# ── manual_steps: a present human does the broken step (Task 1.2) ─────────────

def test_nbkc_manual_step_nav_hands_it_to_the_human(ds, monkeypatch):
    monkeypatch.setitem(ds.CONFIG["banks"]["bank_4"], "manual_steps", ["nav"])
    pauses = _pause_spy(ds, monkeypatch)
    captured: list = []
    monkeypatch.setattr(ds, "_capture_failure", lambda *a, **k: captured.append(a))
    page = _RaisingPage()
    dl = ds.download_nbkc(page, [], 7, 2026, dry_run=False, first_run=False)
    assert dl == []
    assert ("link", "Statements & Docs") not in page.role_calls, \
        "the broken nav must not be attempted when it is a manual step"
    assert len(pauses) == 1 and "manual step: nav" in pauses[0][0]
    assert captured == [], "a configured manual step is not a failure"


def test_bluevine_manual_step_year_hands_it_to_the_human(ds, monkeypatch):
    monkeypatch.setitem(ds.CONFIG["banks"]["bank_3"], "manual_steps", ["year"])
    pauses = _pause_spy(ds, monkeypatch)
    monkeypatch.setattr(ds, "_capture_failure", lambda *a, **k: [])
    page = _RaisingPage()
    dl = ds.download_bluevine(page, [], 7, 2026, dry_run=False, first_run=False)
    assert dl == []
    assert ("button", "Year") not in page.role_calls, \
        "the broken year picker must not be attempted when it is a manual step"
    assert any("manual step: year" in c[0] for c in pauses), pauses
