"""core/bank_otp.py's page half, in real Chromium.

The real SunWest challenge page has not been captured yet (the 2026-10-20
login probe predates the OTP), so these pages cover the shapes a portal
plausibly uses: a labelled code field behind a disabled Verify button (the
Angular form measured on the login screen disables Login the same way), a
"send me a code" step first, and split one-digit boxes. Each finishes by
leaving the auth URL (``#done``), which is how the scripts judge success.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core import bank_otp
from core.bank_otp import EmailOtpSpec, OtpCode, complete_email_otp
from tests.support.browser import chromium

LABELLED = """
<h2>Verify your identity</h2>
<p>We sent a verification code to k***@example.com</p>
<label for="i-x81">Verification Code</label><input id="i-x81" type="text">
<label><input type="checkbox" id="rem"> Remember this device</label>
<button id="v" disabled>Verify</button>
<script>
 const i = document.getElementById('i-x81'), v = document.getElementById('v');
 i.addEventListener('input', () => { v.disabled = i.value.length !== 6; });
 v.addEventListener('click', () => {
   if (i.value === '482913') location.hash = document.getElementById('rem').checked ? 'done-remembered' : 'done';
 });
</script>
"""

SEND_FIRST = """
<h2>Additional verification required</h2>
<p>Choose where to receive your one-time passcode.</p>
<label><input type="radio" name="ch" value="sms"> Text message</label>
<label><input type="radio" name="ch" value="email"> Email</label>
<button id="s">Send Code</button>
<div id="step2" hidden>
  <label for="c">Enter code</label><input id="c">
  <button id="v">Submit</button>
</div>
<script>
 document.getElementById('s').onclick = () => {
   window.channel = document.querySelector('input[name=ch]:checked')?.value;
   document.getElementById('step2').hidden = false;
 };
 document.getElementById('v').onclick = () => {
   if (window.channel === 'email' && document.getElementById('c').value === '482913') location.hash = 'done';
 };
</script>
"""

SPLIT = """
<p>Enter the 6-digit verification code</p>
<div>""" + "".join(f'<input maxlength="1" id="d{i}">' for i in range(6)) + """</div>
<button id="v">Continue</button>
<script>
 document.getElementById('v').onclick = () => {
   const code = [...Array(6).keys()].map(i => document.getElementById('d'+i).value).join('');
   if (code === '482913') location.hash = 'done';
 };
</script>
"""


# The logged-in SunWest dashboard as captured 2026-12-02 (fields only): the
# page a code must NEVER be typed into.
DASHBOARD = """
<h2>Stop Check</h2>
<label for="select-k"> Account </label><input id="select-k" role="combobox" readonly type="text">
<label for="input-w"> Check Number </label><input id="input-w" type="text" maxlength="18">
<label for="amount-u"> Amount </label><input id="amount-u" type="text" inputmode="decimal">
<label for="date-n"> Date Written </label><input id="date-n" type="text" placeholder="MM/DD/YYYY">
<label for="input-f"> Written To </label><input id="input-f" type="text">
<h2>Quick Transfer</h2>
<label for="transferFrom"> From </label><input id="transferFrom" role="combobox" readonly type="text">
<label for="transferTo"> To </label><input id="transferTo" role="combobox" readonly type="text">
<label for="transferAmount"> Amount </label><input id="transferAmount" type="text" inputmode="decimal">
<label for="transferMemo"> Memo </label><input id="transferMemo" type="text" placeholder="Enter Memo">
<button disabled>Review</button><button>Cancel</button>
"""


class Box:
    spec = EmailOtpSpec(sender="otp@bank.example")

    def __init__(self, code="482913", on_wait=None):
        self.code = code
        self.on_wait = on_wait

    def wait_for_code(self, known, since, sleep=None, abort=None):
        if self.on_wait:
            self.on_wait()
            if abort and abort():
                return None
        return OtpCode(self.code, "m-1")


def _done(url: str) -> bool:
    return "#done" in url


@pytest.fixture
def page(request):
    with chromium(request) as browser:
        ctx = browser.new_context()
        p = ctx.new_page()
        p.goto("about:blank")
        yield p
        ctx.close()


def _answer(page, html, code="482913"):
    page.set_content(html)
    return complete_email_otp(page, Box(code), known_ids=set(),
                              since=datetime.now(timezone.utc), logged_in=_done,
                              log=lambda *_: None, detect_seconds=5, finish_seconds=5)


def test_labelled_field_with_disabled_verify_and_remember_device(page):
    out = _answer(page, LABELLED)
    assert out.status == "completed", out
    assert page.url.endswith("#done-remembered")


def test_send_code_step_chooses_email_first(page):
    out = _answer(page, SEND_FIRST)
    assert out.status == "completed", out


def test_split_digit_boxes(page):
    assert _answer(page, SPLIT).status == "completed"


def test_a_wrong_code_is_rejected(page):
    assert _answer(page, LABELLED, code="000000").status == "rejected"


def test_a_page_with_no_challenge_is_no_prompt(page):
    page.set_content("<h1>Loading your accounts…</h1>")
    out = complete_email_otp(page, Box(), known_ids=set(), since=datetime.now(timezone.utc),
                             logged_in=_done, log=lambda *_: None, detect_seconds=2)
    assert out.status == "no_prompt"


def test_the_profile_persists_across_launches(request, tmp_path, monkeypatch):
    try:
        pw = request.getfixturevalue("playwright")
    except pytest.FixtureLookupError:
        pytest.skip("needs pytest-playwright's driver")
    monkeypatch.setattr(bank_otp, "PROFILE_ROOT", tmp_path)
    cookie = {"name": "device", "value": "registered", "url": "https://bank.example",
              "expires": 4102444800}
    ctx, _page, close = bank_otp.launch_bank_context(pw, "TestBank", headless=True)
    ctx.add_cookies([cookie])
    close()

    ctx2, _p2, close2 = bank_otp.launch_bank_context(pw, "TestBank", headless=True)
    try:
        assert [c["value"] for c in ctx2.cookies("https://bank.example")] == ["registered"]
    finally:
        close2()
    assert (tmp_path / "testbank").is_dir()


def test_an_unopenable_profile_falls_back_to_a_fresh_browser(tmp_path, monkeypatch):
    """A profile held by another run (Chromium's ProcessSingleton) or unreadable
    must not stop the login — it falls back and says so."""
    monkeypatch.setattr(bank_otp, "PROFILE_ROOT", tmp_path)
    closed = []

    class Ctx:
        def new_page(self):
            return "page"

    class Browser:
        def new_context(self, **kw):
            assert kw == {"accept_downloads": True}
            return Ctx()

        def close(self):
            closed.append(True)

    class Chromium:
        def launch_persistent_context(self, *a, **k):
            raise RuntimeError("Failed to create a ProcessSingleton for your profile directory")

        def launch(self, **k):
            return Browser()

    msgs = []
    _ctx, page, close = bank_otp.launch_bank_context(
        type("PW", (), {"chromium": Chromium()})(), "TestBank", log=msgs.append,
        accept_downloads=True)
    assert page == "page" and "fresh browser" in msgs[0] and "ProcessSingleton" in msgs[0]
    close()
    assert closed


def test_the_real_dashboard_has_no_code_field(page):
    page.set_content(DASHBOARD)
    assert bank_otp.find_otp_inputs(page) == []


def test_login_finished_by_hand_while_waiting_types_nothing(page):
    page.set_content(LABELLED)
    box = Box(on_wait=lambda: page.evaluate("location.hash = 'done'"))
    out = complete_email_otp(page, box, known_ids=set(), since=datetime.now(timezone.utc),
                             logged_in=_done, log=lambda *_: None, detect_seconds=5)
    assert out.status == "finished_by_hand"
    assert page.input_value("#i-x81") == ""


# SunWest's password page, captured 2026-12-02 (runs 4/5). "PIN" is the
# PASSWORD field; the Continue button carries no `disabled` attribute.
PASSWORD_PAGE = """
<p>= Required Field</p>
<form onsubmit="return false">
<label for="input-cppgqj9qd"> PIN </label>
<input id="input-cppgqj9qd" type="password" placeholder=" " aria-invalid="false">
<a href="#">Forgot PIN?</a>
<button type="button">Cancel</button><button type="submit" id="c">Continue</button>
</form>
<p id="err"></p>
<script>
 const pw = document.getElementById('input-cppgqj9qd');
 window.clicks = 0;
 const advance = () => {
   if (pw.value === 'Wr0ng') { document.getElementById('err').textContent = 'Invalid PIN. Please try again.'; return; }
   pw.disabled = true;
   const l = document.createElement('label'); l.htmlFor = 'input-84049dal1';
   l.textContent = ' Enter Your One-Time Passcode ';
   const i = document.createElement('input'); i.id = 'input-84049dal1'; i.type = 'password';
   document.querySelector('form').prepend(l, i);
   const b = document.getElementById('c'); b.textContent = 'Login';
   b.onclick = () => { if (i.value === '482913' && pw.value === 'S3cret') location.hash = 'done'; };
 };
 // IGNORE_FIRST: the first Continue is swallowed, as the live page did.
 document.getElementById('c').onclick = () => {
   window.clicks++;
   if (window.IGNORE_FIRST && window.clicks === 1) return;
   advance();
 };
 pw.addEventListener('keydown', e => { if (e.key === 'Enter') { window.clicks++; advance(); } });
</script>
"""


def _type_password(page, value="S3cret", ignore_first=False):
    page.set_content(PASSWORD_PAGE)
    page.evaluate(f"window.IGNORE_FIRST = {str(ignore_first).lower()}")
    page.fill("#input-cppgqj9qd", value)
    page.click("#c")


def test_the_pin_field_is_the_password_never_a_code_field(page):
    page.set_content(PASSWORD_PAGE)
    page.fill("#input-cppgqj9qd", "S3cret")
    assert bank_otp.find_otp_inputs(page) == []


def test_a_taken_password_is_confirmed_without_a_retry(page):
    _type_password(page)
    assert bank_otp.confirm_password_submitted(page, _done, wait_seconds=2, log=lambda *_: None)
    assert page.evaluate("window.clicks") == 1


def test_an_ignored_continue_is_retried_once_with_enter(page):
    _type_password(page, ignore_first=True)
    assert bank_otp.confirm_password_submitted(page, _done, wait_seconds=1, log=lambda *_: None)
    assert page.evaluate("window.clicks") == 2
    assert page.is_disabled("#input-cppgqj9qd")


def test_a_refused_password_is_never_resubmitted(page):
    _type_password(page, value="Wr0ng")
    assert not bank_otp.confirm_password_submitted(page, _done, wait_seconds=1, log=lambda *_: None)
    assert page.evaluate("window.clicks") == 1


def test_the_code_goes_in_the_passcode_field_not_the_password(page):
    _type_password(page)
    assert bank_otp.confirm_password_submitted(page, _done, wait_seconds=2, log=lambda *_: None)
    out = complete_email_otp(page, Box(), known_ids=set(), since=datetime.now(timezone.utc),
                             logged_in=_done, log=lambda *_: None,
                             detect_seconds=5, finish_seconds=5)
    assert out.status == "completed", out
    assert page.input_value("#input-cppgqj9qd") == "S3cret"


def test_a_passcode_field_re_rendered_during_the_wait_still_gets_the_code(page):
    """Live 2026-12-02: SunWest's fields carry random ids that change on re-render."""
    _type_password(page)
    assert bank_otp.confirm_password_submitted(page, _done, wait_seconds=2, log=lambda *_: None)
    rerender = """
      const old = document.getElementById('input-84049dal1');
      const fresh = old.cloneNode(); fresh.id = 'input-zz91xk2';
      old.previousElementSibling.htmlFor = 'input-zz91xk2';
      old.replaceWith(fresh);
      document.getElementById('c').onclick = () => {
        if (fresh.value === '482913') location.hash = 'done';
      };"""
    box = Box(on_wait=lambda: page.evaluate(rerender))
    out = complete_email_otp(page, box, known_ids=set(), since=datetime.now(timezone.utc),
                             logged_in=_done, log=lambda *_: None,
                             detect_seconds=5, finish_seconds=5)
    assert out.status == "completed", out
