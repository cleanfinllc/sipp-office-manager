"""SunWest's emailed login code — read from the mailbox, never cached.

SunWest began challenging logins with an emailed code (2026-11) whenever it
sees an unregistered device. The fixtures below copy the SHAPE of the real
messages (sender, subject, body wording, and the digit runs that are NOT the
code: font URLs carrying a version number, the report date/time). The digits
themselves are synthetic.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import bank_otp
from core.bank_otp import (EmailOtpSpec, MailUnavailable, OtpMailbox,
                           complete_email_otp, extract_code, message_time)

REPO = Path(__file__).resolve().parents[2]

_FONT = ("@font-face { font-family: 'Open-Sans'; src: url('/opt/onlinemessenger/"
         "sunwest_azure/26.4.1.20261-0042/web/webapps/WebModule/WEB-INF/css/font/"
         "OpenSans/open_sans_woff/woff2s/OpenSans-Regular.woff2') format('woff2'); }")

USER_VERIFICATION = (
    f"{_FONT} User Verification Request Report Date/Time 12/01/2026 16:12:47 PST "
    "Please do not share this code with anyone. Sunwest Bank will NEVER ask you for "
    "this code. Your user verification code is 482913. If you did not attempt to "
    "register this device please contact customer support.")

ONE_TIME_PASSCODE = (
    f"{_FONT} One Time Passcode Report Date/Time 12/01/2026 13:23:56 PST Please do "
    "not share this code with anyone. Your one-time passcode is 705126")


# ── extract_code ──────────────────────────────────────────────────────────────

def test_reads_the_code_not_the_other_digit_runs():
    assert extract_code(USER_VERIFICATION) == "482913"
    assert extract_code(ONE_TIME_PASSCODE) == "705126"


def test_reads_the_code_from_html():
    html = (f"<html><head><style>{_FONT}</style></head><body><p>Your user "
            "verification code is <b>482913</b>.</p></body></html>")
    assert extract_code(html) == "482913"


def test_a_body_without_the_phrase_has_no_code():
    # Wire notification from the same sender: full of digits, no code.
    wire = (f"{_FONT} Domestic Wire Notification Report Date/Time 12/01/26 13:39:57 "
            "PST Transaction Number: DWR-12345678 Amount: $1,234.56")
    assert extract_code(wire) is None
    assert extract_code("") is None


# ── message_time ──────────────────────────────────────────────────────────────

def test_message_time_reads_gmail_and_graph_dates():
    gm = message_time("Tue, 1 Dec 2026 00:12:47 +0000 (GMT)")
    assert gm == datetime(2026, 12, 1, 0, 12, 47, tzinfo=timezone.utc)
    assert message_time("2026-12-01T00:12:47Z") == gm
    assert message_time("Mon, 30 Nov 2026 16:12:47 -0800") == gm
    assert message_time("") is None
    assert message_time("not a date") is None


# ── EmailOtpSpec ──────────────────────────────────────────────────────────────

def test_spec_needs_a_sender_and_can_be_disabled():
    assert EmailOtpSpec.from_config(None) is None
    assert EmailOtpSpec.from_config({}) is None
    assert EmailOtpSpec.from_config({"subject": "x"}) is None
    assert EmailOtpSpec.from_config({"from": "a@b.example", "enabled": False}) is None
    spec = EmailOtpSpec.from_config({"from": "a@b.example", "subject": "User Verification"})
    assert spec.query() == 'from:a@b.example subject:"User Verification"'
    assert spec.mail_purpose == "bank"


# ── OtpMailbox ────────────────────────────────────────────────────────────────

NOW = datetime(2026, 12, 2, 18, 0, 0, tzinfo=timezone.utc)


def _msg(mid, when, body=USER_VERIFICATION):
    return SimpleNamespace(message_id=mid, date=when.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                           body=body, html_body="")


class FakeMail:
    """Mirrors MailProvider.fetch_messages / get_message as the box calls them."""

    def __init__(self, rounds, fail=False):
        self.rounds = list(rounds)      # successive list results
        self.fail = fail
        self.by_id = {m.message_id: m for r in rounds for m in r}
        self.queries = []

    def fetch_messages(self, query="", max_results=50, newer_than_days=None,
                       folder_scope="default", **_):
        if self.fail:
            raise RuntimeError("invalid_grant")
        self.queries.append((query, newer_than_days, folder_scope))
        cur = self.rounds[0] if len(self.rounds) == 1 else self.rounds.pop(0)
        return SimpleNamespace(messages=[SimpleNamespace(message_id=m.message_id, date=m.date)
                                         for m in cur])

    def get_message(self, message_id, include_body=False):
        assert include_body
        return self.by_id[message_id]


def _box(mail, **kw):
    spec = EmailOtpSpec(sender="otp@bank.example", subject="User Verification",
                        poll_seconds=1, wait_seconds=kw.pop("wait", 10), **kw)
    return OtpMailbox(spec, provider=mail)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_a_code_already_in_the_mailbox_is_never_used():
    old = _msg("old", NOW - timedelta(minutes=1))
    new = _msg("new", NOW + timedelta(seconds=20),
               USER_VERIFICATION.replace("482913", "111222"))
    mail = FakeMail([[old], [new, old]])
    box = _box(mail)
    known = box.snapshot()
    assert known == {"old"}
    clk = Clock()
    got = box.wait_for_code(known, NOW, clock=clk, sleep=clk.sleep,
                            now=lambda: NOW + timedelta(seconds=30))
    assert got.code == "111222" and got.message_id == "new"
    q, days, scope = mail.queries[-1]
    assert q == 'from:otp@bank.example subject:"User Verification"' and days == 1


def test_a_new_id_with_an_old_date_is_ignored():
    stale = _msg("stale", NOW - timedelta(minutes=30))
    clk = Clock()
    got = _box(FakeMail([[stale]]), wait=3).wait_for_code(
        set(), NOW, clock=clk, sleep=clk.sleep, now=lambda: NOW)
    assert got is None


def test_no_code_in_time_is_none_not_an_error():
    clk = Clock()
    assert _box(FakeMail([[]]), wait=3).wait_for_code(
        set(), NOW, clock=clk, sleep=clk.sleep, now=lambda: NOW) is None
    assert clk.t >= 3


def test_an_unreachable_mailbox_is_mail_unavailable():
    with pytest.raises(MailUnavailable):
        _box(FakeMail([[]], fail=True)).snapshot()
    with pytest.raises(MailUnavailable):
        OtpMailbox(EmailOtpSpec(sender="x@y.example"),
                   provider_factory=lambda: (_ for _ in ()).throw(RuntimeError("no key"))).snapshot()


# ── complete_email_otp orchestration (page helpers stubbed) ───────────────────

class Page:
    def __init__(self, url="https://bank.example/auth/verify"):
        self.url = url


def _stub(monkeypatch, *, inputs=True, after_submit=None, challenge=False):
    calls = {}
    monkeypatch.setattr(bank_otp, "find_otp_inputs", lambda p: ["box"] if inputs else [])
    monkeypatch.setattr(bank_otp, "_code_candidate", lambda el: True)
    monkeypatch.setattr(bank_otp, "describe_input", lambda el: 'id="otp"')
    monkeypatch.setattr(bank_otp, "challenge_text_present", lambda p: challenge)
    monkeypatch.setattr(bank_otp, "request_email_code", lambda p: calls.setdefault("send", True))
    monkeypatch.setattr(bank_otp, "enter_code", lambda i, c: calls.setdefault("code", c))
    monkeypatch.setattr(bank_otp, "tick_remember_device", lambda p: calls.setdefault("remember", True))

    def submit(p, inputs=None):
        calls["submit"] = True
        if after_submit:
            p.url = after_submit
        return True
    monkeypatch.setattr(bank_otp, "submit_code", submit)
    return calls


def _logged_in(url):
    return "auth" not in url


def _run(page, box, known, **kw):
    clk = Clock()
    return complete_email_otp(page, box, known_ids=known, since=NOW, logged_in=_logged_in,
                              log=lambda *_: None, sleep=clk.sleep, clock=clk,
                              detect_seconds=3, finish_seconds=3, **kw)


class Box:
    def __init__(self, result=None, exc=None):
        self.spec = EmailOtpSpec(sender="otp@bank.example")
        self.result, self.exc, self.calls = result, exc, 0
        self.finish_page = None

    def wait_for_code(self, known, since, sleep=None, abort=None):
        self.calls += 1
        if self.finish_page is not None:
            self.finish_page.url = "https://bank.example/smallbusiness/dashboard"
            assert abort() is True
            return None
        if self.exc:
            raise self.exc
        return self.result


def test_no_challenge_when_the_device_is_registered(monkeypatch):
    calls = _stub(monkeypatch)
    box = Box()
    out = _run(Page("https://bank.example/smallbusiness/accounts"), box, set())
    assert out.status == "not_required" and out.logged_in
    assert box.calls == 0 and not calls


def test_the_emailed_code_is_entered_remembered_and_submitted(monkeypatch):
    calls = _stub(monkeypatch, after_submit="https://bank.example/smallbusiness/accounts")
    out = _run(Page(), Box(bank_otp.OtpCode("482913", "m1")), set())
    assert out.status == "completed"
    assert calls == {"code": "482913", "remember": True, "submit": True}


def test_a_refused_code_is_rejected_not_success(monkeypatch):
    _stub(monkeypatch)       # url never leaves /auth
    assert _run(Page(), Box(bank_otp.OtpCode("000000", "m1")), set()).status == "rejected"


def test_no_code_and_unreadable_mailbox_are_named(monkeypatch):
    _stub(monkeypatch)
    assert _run(Page(), Box(None), set()).status == "no_code"
    assert _run(Page(), Box(exc=MailUnavailable("down")), set()).status == "mail_unavailable"
    # Snapshot failed before login: no baseline, so no code can be trusted.
    box = Box(bank_otp.OtpCode("1", "m"))
    assert _run(Page(), box, None).status == "mail_unavailable" and box.calls == 0
    assert _run(Page(), None, set()).status == "mail_unavailable"


def test_a_login_finished_by_hand_mid_wait_types_nothing(monkeypatch):
    """Live run 2026-12-02: the login completed while the code was awaited and
    the page became the dashboard (Quick Transfer, Stop Check). Typing there
    would be typing into a money form."""
    calls = _stub(monkeypatch)
    page, box = Page(), Box()
    box.finish_page = page
    out = _run(page, box, set())
    assert out.status == "finished_by_hand" and out.logged_in
    assert "code" not in calls and "submit" not in calls


def test_a_code_field_that_vanished_is_not_typed_into(monkeypatch):
    calls = _stub(monkeypatch)
    seen = iter([["box"]])
    monkeypatch.setattr(bank_otp, "find_otp_inputs", lambda p: next(seen, []))
    out = _run(Page(), Box(bank_otp.OtpCode("482913", "m1")), set())
    assert out.status == "no_prompt" and "code" not in calls


def test_a_re_rendered_code_field_is_found_again(monkeypatch):
    """Live 2026-12-02: SunWest re-rendered the PIN field (new random id) while
    the mail was awaited; the stale handle was refused and the code never typed."""
    calls = _stub(monkeypatch, after_submit="https://bank.example/smallbusiness/accounts")
    seen = iter([["stale"], [], ["fresh"]])
    monkeypatch.setattr(bank_otp, "find_otp_inputs", lambda p: next(seen, ["fresh"]))
    typed = {}
    monkeypatch.setattr(bank_otp, "enter_code", lambda i, c: typed.update(el=i, code=c))
    out = _run(Page(), Box(bank_otp.OtpCode("482913", "m1")), set())
    assert out.status == "completed", out
    assert typed == {"el": ["fresh"], "code": "482913"}


def test_wait_for_code_stops_when_aborted():
    clk = Clock()
    got = _box(FakeMail([[]]), wait=60).wait_for_code(
        set(), NOW, clock=clk, sleep=clk.sleep, now=lambda: NOW, abort=lambda: clk.t >= 3)
    assert got is None and clk.t < 10


def test_the_login_code_mail_is_matched_on_the_sender_alone():
    """The login code arrives as "Out of Band Authorization - One Time Passcode";
    the first live run filtered on "User Verification" and missed it."""
    spec = EmailOtpSpec(sender="otp@bank.example")
    assert spec.query() == "from:otp@bank.example"


def test_an_unrecognised_page_is_no_prompt(monkeypatch):
    calls = _stub(monkeypatch, inputs=False)
    assert _run(Page(), Box(), set()).status == "no_prompt"
    assert "send" not in calls


def test_a_send_code_step_is_pressed_once(monkeypatch):
    calls = _stub(monkeypatch, inputs=False, challenge=True)
    out = _run(Page(), Box(), set())
    assert out.status == "no_prompt" and "no code field" in out.detail
    assert calls.get("send") is True


# ── wiring ────────────────────────────────────────────────────────────────────

DOWNLOADER = (REPO / "modules/bank-downloader/scripts/download-statements.py").read_text()
BALANCES = (REPO / "modules/cash-management/scripts/fetch-sunwest-balances.py").read_text()


@pytest.mark.parametrize("src", [DOWNLOADER, BALANCES], ids=["downloader", "balances"])
def test_both_sunwest_logins_answer_the_emailed_code(src):
    assert "bank_otp.complete_email_otp(" in src
    # Snapshot BEFORE the password goes in, so an older code is never reused.
    assert src.index(".snapshot()") < src.index("bank_otp.complete_email_otp(")
    # A persistent profile, so a registered device stays registered.
    assert re.search(r'launch_bank_context\(\s*pw, "sunwest"', src)
    # The password click is CONFIRMED: it was silently ignored on 2026-12-02.
    assert "bank_otp.confirm_password_submitted(" in src
    # The bulletin banner intercepted every click on 2026-12-02.
    assert "bank_otp.hide_sunwest_bulletins(page)" in src


def test_the_balance_fetch_closes_through_the_profile_closer():
    assert "browser.close()" not in BALANCES and "close_browser()" in BALANCES


def test_sunwest_launch_in_the_downloader_uses_the_profile():
    block = DOWNLOADER.split('if bank_key == "bank_1":', 1)[1].split('elif bank_key == "bank_2":', 1)[0]
    assert "launch_bank_context" in block and "close_browser()" in block
    assert "pw.chromium.launch(" not in block


def test_profiles_are_never_committed_or_baked():
    assert "modules/*/.browser-profiles/" in (REPO / ".gitignore").read_text()
    assert "**/.browser-profiles" in (REPO / ".dockerignore").read_text()
    assert bank_otp.PROFILE_ROOT.relative_to(REPO).parts[:2] == ("modules", "bank-downloader")


def test_the_template_declares_the_otp_block():
    import json
    cfg = json.loads((REPO / "modules/bank-downloader/bank-config.example.json").read_text())
    spec = EmailOtpSpec.from_config(cfg["banks"]["bank_1"].get("otp_email"))
    assert spec is not None and spec.subject == ""


# ── The PIN, not the password (operator, 2026-12-02) ──────────────────────────

def test_the_login_secret_is_the_pin_with_legacy_files_honoured():
    assert bank_otp.sunwest_pin({"pin": "p1n", "password": "old"}) == "p1n"
    # A file written before the PIN rename held what was typed into the PIN box.
    assert bank_otp.sunwest_pin({"password": "legacy"}) == "legacy"
    with pytest.raises(KeyError, match="encrypt-sunwest-creds"):
        bank_otp.sunwest_pin({"company_id": "c", "user_id": "u"})


@pytest.mark.parametrize("src", [DOWNLOADER, BALANCES])
def test_both_logins_type_the_pin_not_the_password(src):
    assert "bank_otp.sunwest_pin(creds)" in src
    start = ("def _sw_auto_login(page, creds" if "def _sw_auto_login(page, creds" in src
             else "def auto_login(page, creds")
    body = src[src.index(start):]
    body = body[:body.index("\ndef ", 1)]
    assert 'creds["password"]' not in body


def test_the_setup_script_stores_the_pin_and_confirms_it():
    src = (REPO / "modules/cash-management/scripts/encrypt-sunwest-creds.py").read_text()
    assert '"pin":' in src and '"password":' not in src
    assert src.count("getpass.getpass(") >= 4      # PIN + confirm, master + confirm
    assert "Confirm PIN" in src
