"""bank_download_attempts must say what happened on every path.

Until this change, success rows were keyed on the downloaded filename
(``path.stem``) while failures were keyed on the account — so a success and a
failure for the same account never shared a key — and several failure paths
wrote nothing at all, so a run that handed a statement to a human via ``pause``
left no trace. Nothing reads this table yet (no migration, no reader), so
changing the key is not a contract break; old rows keep their filename keys.

Everything here spies ``_record_download_attempt`` (a list, never the database)
and asserts the ``(bank, account_id, month, outcome, error_msg)`` it gets.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "bank-downloader" / "scripts" / "download-statements.py"


@pytest.fixture(scope="module")
def ds(download_statements_loader):
    """The script, executed against the tracked sanitized bank-config example
    (tests/unit/conftest.py) — never the gitignored tenant file."""
    return download_statements_loader("_download_statements_attempts")


@pytest.fixture
def records(ds, monkeypatch):
    """Spy for _record_download_attempt — a list, never the database."""
    rows: list = []
    monkeypatch.setattr(ds, "_record_download_attempt", lambda *a, **k: rows.append(a))
    monkeypatch.setattr(ds, "_LOGIN_FAILURES", {})
    return rows


@pytest.fixture
def quiet(ds, monkeypatch, tmp_path):
    """Silence pause() and keep any staged file inside tmp_path."""
    monkeypatch.setattr(ds, "pause", lambda *a, **k: None)
    monkeypatch.setattr(ds, "STAGING_DIR", tmp_path)
    return tmp_path


class _Noop:
    def wait_for(self, **k):
        return None

    def click(self, **k):
        return None

    def fill(self, *a, **k):
        return None

    @property
    def first(self):
        return self


class _SucceedingPage:
    """Every locator succeeds; downloads write a small file into staging."""

    def __init__(self, filename="statement.pdf"):
        self._filename = filename
        self.url = "https://portal.example/statements"

    def goto(self, *a, **k):
        return None

    def wait_for_load_state(self, *a, **k):
        return None

    def get_by_role(self, role, name=None, **kw):
        return _Noop()

    def get_by_text(self, *a, **k):
        return _Noop()

    def locator(self, *a, **k):
        return _Noop()

    def expect_download(self, **kw):
        return _Expect(self._filename)


class _Expect:
    def __init__(self, filename):
        self.value = _Download(filename)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Download:
    def __init__(self, filename):
        self.suggested_filename = filename

    def save_as(self, path):
        Path(path).write_bytes(b"%PDF-1.4 fake")


class _YearFailsPage(_SucceedingPage):
    """Navigation succeeds but the Bluevine year picker raises."""

    def get_by_role(self, role, name=None, **kw):
        if name == "Year":
            raise RuntimeError("Locator.click: Timeout 8000ms exceeded")
        return _Noop()


# ── Per-account outcomes ─────────────────────────────────────────────────────

def test_sunwest_per_account_failure_is_recorded_under_the_account(ds, monkeypatch, records, quiet):
    monkeypatch.setattr(ds, "_sw_navigate_to_statements_page", lambda page: True)
    monkeypatch.setattr(ds, "_sw_set_statement_type", lambda page, t: True)
    monkeypatch.setattr(ds, "_sw_set_period", lambda page, p: True)
    monkeypatch.setattr(ds, "_sw_set_account", lambda page, last4: False)
    monkeypatch.setattr(ds, "_capture_failure", lambda *a, **k: [])
    page = _SucceedingPage()
    accounts = [{"entity": "Maplewood Ave Solar LLC", "acct_last4": "3376",
                 "acct_display": "XXXXXX3376"}]
    dl = ds.download_sunwest(page, accounts, 7, 2026, dry_run=False, first_run=False)
    assert dl == []
    assert len(records) == 1
    bank, account_id, month, outcome, msg = records[0]
    assert bank == ds.CONFIG["banks"]["bank_1"]["name"]
    assert account_id == "*3376", "the row is keyed on the account, not a filename"
    assert month == "2026-07"
    assert outcome == "failed"
    assert "not found" in msg


def test_nbkc_per_account_success_is_keyed_on_the_account_not_the_filename(
        ds, monkeypatch, records, quiet):
    monkeypatch.setattr(ds, "_manual_step", lambda cfg, step: False)
    # The Q2 documents flow (2026-10-21) is pinned by test_bank_nbkc_flow.py;
    # here only the attempt-row key matters, so the three steps are stubbed.
    monkeypatch.setattr(ds, "_nbkc_goto_statements", lambda page: object())
    monkeypatch.setattr(ds, "_nbkc_select_account", lambda frame, acct: "already")
    def _fetch(page, frame, month_word, year, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4 fake")
        return dest
    monkeypatch.setattr(ds, "_nbkc_fetch_statement", _fetch)
    page = _SucceedingPage("nbkc-download.pdf")
    accounts = [{"entity": "Example Capital LLC", "acct": "5553229"}]
    dl = ds.download_nbkc(page, accounts, 7, 2026, dry_run=False, first_run=False)
    assert len(dl) == 1
    assert records == [(ds.CONFIG["banks"]["bank_4"]["name"], "*3229", "2026-07", "success")]


def test_skip_auto_account_records_a_manual_outcome(ds, monkeypatch, records, quiet):
    monkeypatch.setattr(ds, "_manual_step", lambda cfg, step: False)
    monkeypatch.setattr(ds, "_nbkc_goto_statements", lambda page: object())
    page = _SucceedingPage()
    accounts = [{"entity": "Example Capital LLC", "acct": "5553229", "skip_auto": True}]
    ds.download_nbkc(page, accounts, 7, 2026, dry_run=False, first_run=False)
    assert records == [(ds.CONFIG["banks"]["bank_4"]["name"], "*3229", "2026-07", "manual")]


# ── Bank-level outcomes ──────────────────────────────────────────────────────

def test_unattended_manual_login_skip_is_recorded_as_failed(ds, monkeypatch, records, quiet):
    monkeypatch.setenv("SIPP_UNATTENDED", "1")
    monkeypatch.setattr(ds, "_bluevine_load_credentials", lambda: None)
    page = _SucceedingPage()
    dl = ds.download_bluevine(page, [], 7, 2026, dry_run=False, first_run=True)
    assert dl == []
    assert records == [(ds.CONFIG["banks"]["bank_3"]["name"], "*", "2026-07", "failed",
                        "unattended: manual login required")]


def test_bluevine_year_warning_is_not_recorded_as_a_failure(ds, monkeypatch, records, quiet):
    """The statement still downloads after a year warning (OPEN_WORK.md:315).
    A warning is not an outcome — recording it would be the noise item 7 was
    about."""
    monkeypatch.setattr(ds, "_manual_step", lambda cfg, step: False)
    monkeypatch.setattr(ds, "_capture_failure", lambda *a, **k: [])
    page = _YearFailsPage()
    dl = ds.download_bluevine(page, [], 7, 2026, dry_run=False, first_run=False)
    assert dl == []
    assert records == [], "a year warning must not write an attempt row"


# ── The filename-keyed loops are gone ────────────────────────────────────────

def test_main_no_longer_keys_a_success_row_on_a_filename():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    main = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "main")
    offenders = []
    for node in ast.walk(main):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "_record_download_attempt"):
            for arg in node.args:
                if isinstance(arg, ast.Attribute) and arg.attr == "stem":
                    offenders.append(ast.dump(node))
    assert not offenders, f"main() still keys a success row on path.stem: {offenders}"


# ── A login failure covers every month of the run, not only the first ───────

class _FakePlaywright:
    """Enough of sync_playwright() for main()'s per-bank block: a browser that
    opens a context and a page and closes. No bank function is reached — the
    one under test is monkeypatched."""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    class chromium:
        @staticmethod
        def launch(**kw):
            return _FakePlaywright._Browser()

    class _Browser:
        def new_context(self, **kw):
            return self

        def new_page(self):
            return _FakePlaywright._Page()

        def close(self):
            return None

    class _Page:
        # bank_otp.hide_sunwest_bulletins styles every SunWest page.
        def add_init_script(self, script):
            return None

        def add_style_tag(self, content=None):
            return None

        def close(self):
            return None


def test_a_first_month_login_failure_is_recorded_for_every_month_of_the_run(
        ds, monkeypatch, records, quiet):
    """Login runs once per bank (first_run), so a backfill whose login failed
    used to carry one bank-level row for the first month and nothing bank-level
    for the rest. main() now copies the cause to the remaining months."""
    name = ds.CONFIG["banks"]["bank_1"]["name"]
    monkeypatch.setattr(ds, "sync_playwright", lambda: _FakePlaywright())

    def _login_fails(page, accounts, m, y, dry_run, first_run=True):
        if first_run:
            ds._record_login_failure(name, m, y, "login timed out")
        return []

    monkeypatch.setattr(ds, "download_sunwest", _login_fails)
    monkeypatch.setattr(ds.sys, "argv", ["download-statements.py", "--bank", "bank_1",
                                         "--start-date", "01-2026", "--end-date", "03-2026"])
    ds.main()
    assert records == [
        (name, "*", "2026-01", "failed", "login timed out"),
        (name, "*", "2026-02", "failed", "login timed out"),
        (name, "*", "2026-03", "failed", "login timed out"),
    ]


def test_a_successful_first_month_carries_nothing(ds, records):
    ds._carry_login_failure("SomeBank", [(1, 2026), (2, 2026)])
    assert records == []


def test_the_carry_is_one_shot(ds, records):
    ds._record_login_failure("SomeBank", 1, 2026, "browser closed")
    ds._carry_login_failure("SomeBank", [(1, 2026), (2, 2026)])
    ds._carry_login_failure("SomeBank", [(1, 2026), (2, 2026)])
    assert records == [("SomeBank", "*", "2026-01", "failed", "browser closed"),
                       ("SomeBank", "*", "2026-02", "failed", "browser closed")]
