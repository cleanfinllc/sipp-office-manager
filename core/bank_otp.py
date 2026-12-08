"""Email-delivered one-time passcodes for bank portal logins.

SunWest (CSI olbanking) began challenging logins with an emailed code in
2026-11. The challenge is a DEVICE check — the mail reads "If you did not
attempt to register this device please contact customer support" — so it fires
for a browser the portal does not recognise. Two halves answer it:

1. A persistent browser profile per bank (``launch_bank_context``), so a device
   registered once stays registered. The scripts used to start a fresh Chromium
   every run, which is a new device every run.
2. When the challenge does appear, the code is read from the mailbox the bank
   sends it to (``OtpMailbox``) and typed in (``complete_email_otp``), so an
   unattended run can finish the login with no human.

Measured against real mail and a live login (2026-12-02), sender
``sunwest@olbanking.com``. The LOGIN code is

    subject  "Out of Band Authorization - One Time Passcode"
    body     "... Your one-time passcode is 123456"

and a device registration sends "Sunwest Bank - User Verification" ("Your user
verification code is 123456"). The first live run filtered on the
registration subject and waited out the real login code, so the spec matches
the SENDER only; wire notifications from the same sender carry no
"code is" phrase and are skipped by ``extract_code``.

**Never type into a logged-in page.** In that same run the login finished while
the code was being waited for, and the page became the dashboard, with Quick
Transfer and Stop Check forms on it. A code field found on such a page is a
money form. So the wait stops as soon as the login completes, the page is
re-checked immediately before typing, and fields a code never goes in (combobox,
read-only, decimal) are never candidates.

The body also carries digit runs that are NOT the code (font URLs with version
numbers, the report date/time), so the code is read only from the
"code is NNNNNN" phrase — never "the first six digits".

A code is accepted only from a message that was NOT already in the mailbox
before the login submitted (``snapshot`` → ``wait_for_code(known_ids=...)``),
and that is younger than ``max_age_minutes``. Reusing an older code would
submit a stale passcode and could lock the account.

Nothing here logs the code itself.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent

#: "code is 123456", "passcode is 123456", "code: 123456". Anchored on the
#: phrase because the body holds other digit runs (see module docstring).
DEFAULT_CODE_PATTERN = r"(?:code|passcode)\s*(?:is|:)\s*(\d{4,8})(?!\d)"

#: Profiles live under a bind-mounted directory (``modules/``) so a registered
#: device survives a container restart. Gitignored and dockerignored: a profile
#: holds the bank's session cookies.
PROFILE_ROOT = REPO_ROOT / "modules" / "bank-downloader" / ".browser-profiles"


# ── Config ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class EmailOtpSpec:
    """Where a bank's emailed code arrives and how to read it.

    Built from a bank's ``otp_email`` block in bank-config.json::

        "otp_email": {
          "from": "sunwest@olbanking.com",
          "mail_purpose": "bank"
        }

    ``mail_purpose`` picks the mailbox through the normal resolver
    (``tenant.json -> mail_mailboxes[purpose]``, else the default mailbox), so
    point it at whichever inbox the bank user's email address delivers to.
    """
    sender: str
    subject: str = ""
    code_pattern: str = DEFAULT_CODE_PATTERN
    mail_purpose: str = "bank"
    wait_seconds: int = 120
    poll_seconds: int = 5
    max_age_minutes: int = 15
    remember_device: bool = True

    @classmethod
    def from_config(cls, cfg: dict | None) -> "EmailOtpSpec | None":
        """None when the block is absent, disabled, or names no sender."""
        if not cfg or cfg.get("enabled") is False:
            return None
        sender = str(cfg.get("from") or "").strip()
        if not sender:
            return None
        return cls(
            sender=sender,
            subject=str(cfg.get("subject") or "").strip(),
            code_pattern=cfg.get("code_pattern") or DEFAULT_CODE_PATTERN,
            mail_purpose=cfg.get("mail_purpose") or "bank",
            wait_seconds=int(cfg.get("wait_seconds", 120)),
            poll_seconds=int(cfg.get("poll_seconds", 5)),
            max_age_minutes=int(cfg.get("max_age_minutes", 15)),
            remember_device=bool(cfg.get("remember_device", True)),
        )

    def query(self) -> str:
        """Portable query (``from:`` / ``subject:`` work on Gmail and Graph)."""
        q = f"from:{self.sender}"
        if self.subject:
            q += f' subject:"{self.subject}"'
        return q


# ── Mail side (pure + provider) ───────────────────────────────────────────────

_TAG_RE = re.compile(r"<[^>]+>")
_STYLE_RE = re.compile(r"<(style|script)\b.*?</\1>", re.I | re.S)


def extract_code(text: str, pattern: str = DEFAULT_CODE_PATTERN) -> str | None:
    """The passcode in a message body (plain text or HTML), or None."""
    if not text:
        return None
    flat = _TAG_RE.sub(" ", _STYLE_RE.sub(" ", text))
    flat = re.sub(r"\s+", " ", flat)
    m = re.search(pattern, flat, re.I)
    return m.group(1) if m else None


def message_time(date_value: str | None) -> datetime | None:
    """A message's Date as an aware UTC datetime (RFC 2822 or ISO-8601)."""
    if not date_value:
        return None
    s = str(date_value).strip()
    dt: datetime | None = None
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class MailUnavailable(RuntimeError):
    """The mailbox could not be asked — not the same as "no code arrived"."""


@dataclass(frozen=True)
class OtpCode:
    code: str
    message_id: str


class OtpMailbox:
    """Reads a bank's emailed passcodes from the tenant mailbox."""

    def __init__(self, spec: EmailOtpSpec, provider: Any = None,
                 provider_factory: Callable[[], Any] | None = None):
        self.spec = spec
        self._provider = provider
        self._factory = provider_factory

    def _mail(self):
        if self._provider is None:
            try:
                if self._factory is not None:
                    self._provider = self._factory()
                else:
                    from core.providers.mail.factory import get_mail_provider
                    self._provider = get_mail_provider(purpose=self.spec.mail_purpose)
            except Exception as exc:  # noqa: BLE001 — any failure = unreachable
                raise MailUnavailable(f"mail provider unavailable: {exc}") from exc
        return self._provider

    def _list(self) -> list:
        try:
            res = self._mail().fetch_messages(
                query=self.spec.query(), max_results=10,
                newer_than_days=1, folder_scope="anywhere")
        except MailUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MailUnavailable(f"mailbox search failed: {exc}") from exc
        return list(res.messages)

    def snapshot(self) -> set[str]:
        """Ids of matching messages already present — never a valid answer."""
        return {m.message_id for m in self._list()}

    def wait_for_code(self, known_ids: set[str], since: datetime, *,
                      timeout_s: float | None = None,
                      clock: Callable[[], float] = time.monotonic,
                      sleep: Callable[[float], None] = time.sleep,
                      now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                      abort: Callable[[], bool] | None = None,
                      ) -> OtpCode | None:
        """Poll until a NEW message carrying a code arrives, or time runs out.

        ``since`` is when the login was submitted; a message dated more than
        two minutes before it (clock skew allowance) or older than
        ``max_age_minutes`` is ignored even when its id is new.
        """
        timeout = self.spec.wait_seconds if timeout_s is None else timeout_s
        deadline = clock() + timeout
        floor = since - timedelta(minutes=2)
        tried: set[str] = set(known_ids)
        while True:
            if abort is not None and abort():
                return None
            for msg in self._list():
                if msg.message_id in tried:
                    continue
                tried.add(msg.message_id)
                when = message_time(msg.date)
                if when is not None:
                    if when < floor or now() - when > timedelta(minutes=self.spec.max_age_minutes):
                        continue
                try:
                    full = self._mail().get_message(msg.message_id, include_body=True)
                except Exception as exc:  # noqa: BLE001
                    raise MailUnavailable(f"could not read message: {exc}") from exc
                code = (extract_code(full.body, self.spec.code_pattern)
                        or extract_code(full.html_body, self.spec.code_pattern))
                if code:
                    return OtpCode(code=code, message_id=msg.message_id)
            if clock() >= deadline:
                return None
            sleep(self.spec.poll_seconds)


# ── Browser side ──────────────────────────────────────────────────────────────

def profile_dir(bank: str) -> Path:
    """Persistent Chromium profile for one bank portal."""
    return PROFILE_ROOT / re.sub(r"[^a-z0-9_-]+", "-", bank.lower())


def launch_bank_context(pw, bank: str, *, headless: bool = False,
                        args: list[str] | None = None, log=print, **ctx_kwargs):
    """A browser context that remembers this bank's registered device.

    Returns ``(context, page, close)``. Falls back to a throwaway context when
    the profile is in use (another run holds it — Chromium locks a profile to
    one process) or cannot be opened; the fallback still logs in, it just
    looks like a new device to the bank.
    """
    d = profile_dir(bank)
    try:
        d.mkdir(parents=True, exist_ok=True)
        try:
            d.chmod(0o700)
        except OSError:
            pass
        ctx = pw.chromium.launch_persistent_context(
            str(d), headless=headless, args=args or [], **ctx_kwargs)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        return ctx, page, ctx.close
    except Exception as exc:  # noqa: BLE001
        log(f"  ⚠ Saved {bank} browser profile unavailable ({str(exc).splitlines()[0][:160]}) "
            "— using a fresh browser; the bank will see a new device.")
        browser = pw.chromium.launch(headless=headless, args=args or [])
        ctx = browser.new_context(**ctx_kwargs)
        return ctx, ctx.new_page(), browser.close


_CHALLENGE_TEXT = re.compile(
    r"verification code|one[- ]?time (?:pass)?code|passcode|security code|"
    r"verify (?:your )?identity|register (?:this )?device|enter (?:the )?code",
    re.I)
# Never "pin": SunWest labels its PASSWORD field "PIN" (captured 2026-12-02 —
# the field the login fills, which goes `disabled` once accepted), and the
# emailed code goes in a SECOND field, "Enter Your One-Time Passcode", that
# appears only after Continue. Matching "pin" picked the password field.
_CODE_LABEL = re.compile(r"\b(?:code|passcode|one[- ]?time|otp|token)\b", re.I)
_LOGIN_REFUSED = re.compile(
    r"invalid|incorrect|locked|not recogni[sz]ed|try again|does not match", re.I)
_EMAIL_CHOICE = re.compile(r"e-?mail", re.I)
_SEND_BUTTON = re.compile(
    r"^\s*(?:send(?: me)?(?: an?| the)?(?: verification| security)?(?: code| passcode)?"
    r"|e-?mail(?: me)?(?: the| a)?(?: code)?|get (?:a )?code|request (?:a )?code)\s*$", re.I)
_REMEMBER = re.compile(r"remember|trust|register|don.?t ask|recogni[sz]e", re.I)
_SUBMIT = re.compile(
    r"^\s*(?:verify|submit|continue|confirm|next|log ?in|sign ?in|done|register(?: device)?)\s*$",
    re.I)

_OTP_CSS = (
    'input[autocomplete="one-time-code"]',
    'input[name*="otp" i]', 'input[id*="otp" i]',
    'input[name*="passcode" i]', 'input[id*="passcode" i]',
    'input[name*="code" i]', 'input[id*="code" i]',
    'input[placeholder*="code" i]', 'input[aria-label*="code" i]',
)


def _visible(loc) -> bool:
    try:
        return loc.is_visible()
    except Exception:  # noqa: BLE001
        return False


def _code_candidate(el) -> bool:
    """A visible, typeable text box — never a dropdown, read-only or money field."""
    try:
        if not _visible(el):
            return False
        if (el.get_attribute("type") or "text").lower() not in ("text", "tel", "number", "password"):
            return False
        if el.get_attribute("readonly") is not None or el.get_attribute("role") == "combobox":
            return False
        if (el.get_attribute("inputmode") or "").lower() == "decimal":
            return False
        return el.is_editable()
    except Exception:  # noqa: BLE001
        return False


def find_otp_inputs(page) -> list:
    """The code field(s) on a challenge page: one input, or 4-8 one-digit boxes."""
    boxes = [b for b in page.locator('input[maxlength="1"]').all() if _code_candidate(b)]
    if 4 <= len(boxes) <= 8:
        return boxes
    try:
        lab = page.get_by_label(_CODE_LABEL)
        for i in range(lab.count()):
            el = lab.nth(i)
            if _code_candidate(el):
                return [el]
    except Exception:  # noqa: BLE001
        pass
    for css in _OTP_CSS:
        for el in page.locator(css).all():
            if _code_candidate(el):
                return [el]
    return []


def describe_input(el) -> str:
    """id / name / placeholder / aria-label of a field, for the run log."""
    try:
        parts = [f'{a}="{el.get_attribute(a)}"' for a in ("id", "name", "placeholder", "aria-label")
                 if el.get_attribute(a)]
        return " ".join(parts) or "(no identifying attributes)"
    except Exception:  # noqa: BLE001
        return "(unreadable)"


def challenge_text_present(page) -> bool:
    try:
        return bool(_CHALLENGE_TEXT.search(page.locator("body").inner_text(timeout=2_000)))
    except Exception:  # noqa: BLE001
        return False


def _click_first(page, role: str, name: re.Pattern) -> bool:
    try:
        loc = page.get_by_role(role, name=name)
        for i in range(loc.count()):
            el = loc.nth(i)
            if _visible(el) and el.is_enabled():
                el.click(timeout=5_000)
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def request_email_code(page) -> bool:
    """Choose email delivery and press Send, when the portal asks first."""
    try:
        radio = page.get_by_role("radio", name=_EMAIL_CHOICE)
        if radio.count() and _visible(radio.first):
            radio.first.check(timeout=3_000)
    except Exception:  # noqa: BLE001
        pass
    return _click_first(page, "button", _SEND_BUTTON) or _click_first(page, "link", _SEND_BUTTON)


def tick_remember_device(page) -> bool:
    try:
        box = page.get_by_role("checkbox", name=_REMEMBER)
        for i in range(box.count()):
            el = box.nth(i)
            if _visible(el) or el.is_enabled():
                if not el.is_checked():
                    el.check(timeout=3_000, force=True)
                return True
    except Exception:  # noqa: BLE001
        pass
    try:
        lab = page.get_by_text(_REMEMBER).first
        if _visible(lab):
            lab.click(timeout=3_000)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def enter_code(inputs: list, code: str) -> None:
    if len(inputs) > 1:
        for box, digit in zip(inputs, code):
            box.fill(digit)
    else:
        inputs[0].fill(code)


def submit_code(page, inputs: list | None = None) -> bool:
    """Press the challenge form's submit button once it is enabled.

    The fallback presses Enter IN THE CODE FIELD — never on the page, which
    could submit whatever form has focus.
    """
    try:
        btn = page.get_by_role("button", name=_SUBMIT)
        for i in range(btn.count()):
            el = btn.nth(i)
            if not _visible(el):
                continue
            try:
                page.wait_for_function(
                    "b => !b.disabled && b.getAttribute('aria-disabled') !== 'true'",
                    arg=el.element_handle(), timeout=5_000)
            except Exception:  # noqa: BLE001
                pass
            el.click(timeout=5_000)
            return True
    except Exception:  # noqa: BLE001
        pass
    if inputs:
        try:
            inputs[-1].press("Enter")
            return True
        except Exception:  # noqa: BLE001
            pass
    return False


@dataclass(frozen=True)
class OtpOutcome:
    """``status`` is one of:

    not_required      the login finished without a challenge
    completed         the emailed code was entered and the login finished
    finished_by_hand  the login finished while the code was being waited
                      for (a person typed it) — logged in, nothing was typed
    no_prompt         the page neither finished nor showed a recognisable
                      challenge — the caller falls back to its normal wait
    mail_unavailable  the mailbox could not be searched
    no_code           no new code arrived in time
    rejected          a code was entered but the login did not finish
    """
    status: str
    detail: str = ""

    @property
    def logged_in(self) -> bool:
        return self.status in ("not_required", "completed", "finished_by_hand")


# SunWest's informational bulletin ("Holiday Processing Hours", 2026-12-02)
# sits over the statements form and the account picker: every Playwright click
# failed with "bulletin-item ... intercepts pointer events" and all six
# November statements fell back to "download manually".
_HIDE_BULLETINS_CSS = "app-bulletin-banner, .bulletin-item, #bulletinsId { display: none !important; }"
_HIDE_BULLETINS_JS = (
    "(() => { const add = () => { const s = document.createElement('style');"
    " s.textContent = " + repr(_HIDE_BULLETINS_CSS) + "; document.documentElement.appendChild(s); };"
    " if (document.documentElement) add();"
    " else document.addEventListener('DOMContentLoaded', add); })();")


def hide_sunwest_bulletins(page) -> None:
    """Hide SunWest's bulletin banner on this and every later document.

    The banner is a notice, not a step: hiding it changes nothing the bank
    records. An init script covers each later navigation; the style tag
    covers a page that is already loaded.
    """
    page.add_init_script(_HIDE_BULLETINS_JS)
    try:
        page.add_style_tag(content=_HIDE_BULLETINS_CSS)
    except Exception:  # noqa: BLE001 — about:blank before the first goto
        pass


def sunwest_pin(creds: dict) -> str:
    """The secret SunWest's login asks for after the User ID: the PIN.

    SunWest's second login page has ONE field, labelled "PIN" (confirmed by the
    operator 2026-12-02: the account PASSWORD is never asked at login, and it
    differs from the PIN). encrypt-sunwest-creds.py now stores it as `pin`; a
    file written before that has only `password`, which is what the login always
    typed into this field, so it is still honoured.
    """
    secret = creds.get("pin") or creds.get("password")
    if not secret:
        raise KeyError("SunWest credentials hold no PIN — re-run "
                       "modules/cash-management/scripts/encrypt-sunwest-creds.py")
    return secret


def _password_step_state(page, logged_in: Callable[[str], bool]) -> str:
    """advanced | refused | pending — has the portal taken the password?"""
    if logged_in(page.url):
        return "advanced"
    try:
        pw = [el for el in page.locator('input[type="password"]').all() if _visible(el)]
        if len(pw) >= 2 or any(el.get_attribute("disabled") is not None for el in pw):
            return "advanced"      # password greyed out / passcode field shown
        if not pw:
            return "advanced"      # the password page has gone
        if _LOGIN_REFUSED.search(page.locator("body").inner_text(timeout=2_000)):
            return "refused"
    except Exception:  # noqa: BLE001
        pass
    return "pending"


def confirm_password_submitted(page, logged_in: Callable[[str], bool], *,
                               wait_seconds: float = 10, log=print,
                               sleep: Callable[[float], None] | None = None,
                               clock: Callable[[], float] = time.monotonic) -> bool:
    """Make sure the click on the password page's Continue actually took.

    Live 2026-12-02: three SunWest runs left the password typed into the "PIN"
    field with Continue never acted on — the button carries no `disabled`
    attribute, so waiting for "enabled" proved nothing — and no code was ever
    emailed. Wait for the page to move; if it has not, press Enter in the
    password field ONCE. A refusal on the page is never retried: a second
    submit of a wrong password is a second failed login.
    """
    if sleep is None:
        def sleep(seconds: float) -> None:
            page.wait_for_timeout(int(seconds * 1000))
    for attempt in (1, 2):
        end = clock() + wait_seconds
        while True:
            state = _password_step_state(page, logged_in)
            if state == "advanced":
                return True
            if state == "refused":
                log("  ✗ The bank refused the password — not retrying.")
                return False
            if clock() >= end:
                break
            sleep(0.5)
        if attempt == 1:
            log("  ⚠ The password page did not move after Continue — pressing Enter once.")
            try:
                page.locator('input[type="password"]').first.press("Enter")
            except Exception:  # noqa: BLE001
                break
    log("  ✗ The password page never moved on.")
    return False


def complete_email_otp(page, mailbox: OtpMailbox | None, *, known_ids: set[str] | None,
                       since: datetime, logged_in: Callable[[str], bool],
                       detect_seconds: float = 20, finish_seconds: float = 30,
                       refind_seconds: float = 10,
                       log=print, sleep: Callable[[float], None] | None = None,
                       clock: Callable[[], float] = time.monotonic) -> OtpOutcome:
    """Answer an emailed-code challenge after the password was submitted.

    Waits go through ``page.wait_for_timeout`` by default: Playwright's sync
    API updates ``page.url`` only while it is driving the browser, so a plain
    ``time.sleep`` would leave the "has the login finished?" check reading a
    stale URL for the whole mail wait.
    """
    if sleep is None:
        def sleep(seconds: float) -> None:
            page.wait_for_timeout(int(seconds * 1000))
    deadline = clock() + detect_seconds
    inputs: list = []
    requested = False
    while True:
        if logged_in(page.url):
            return OtpOutcome("not_required")
        inputs = find_otp_inputs(page)
        if inputs:
            break
        if challenge_text_present(page) and not requested:
            requested = request_email_code(page)
            if requested:
                log("  ✉  Asked the bank to email a verification code.")
        if clock() >= deadline:
            if challenge_text_present(page):
                return OtpOutcome("no_prompt", "challenge text shown but no code field found")
            return OtpOutcome("no_prompt")
        sleep(1)

    log(f"  ✉  Verification code requested (field: {describe_input(inputs[0])}) — "
        "reading it from the mailbox …")
    if mailbox is None:
        return OtpOutcome("mail_unavailable", "no otp_email configured for this bank")
    if known_ids is None:
        return OtpOutcome("mail_unavailable", "mailbox could not be read before login")
    try:
        found = mailbox.wait_for_code(known_ids, since, sleep=sleep,
                                      abort=lambda: logged_in(page.url))
    except MailUnavailable as exc:
        return OtpOutcome("mail_unavailable", str(exc))
    if logged_in(page.url):
        return OtpOutcome("finished_by_hand", "the login completed while the code was awaited")
    if found is None:
        return OtpOutcome("no_code", f"no new code from {mailbox.spec.sender} within "
                                     f"{mailbox.spec.wait_seconds}s")
    # Find the field AGAIN right before typing, never reuse the one seen before
    # the wait: SunWest's page re-renders it with a new random id while the
    # mail is awaited (live 2026-12-02 — the stale handle failed the check and
    # a code that had arrived was never typed). A fresh lookup applies every
    # safety filter again, and a finished login still types nothing.
    end = clock() + refind_seconds
    while True:
        if logged_in(page.url):
            return OtpOutcome("finished_by_hand", "the login completed while the code was awaited")
        inputs = find_otp_inputs(page)
        if inputs:
            break
        if clock() >= end:
            return OtpOutcome("no_prompt", "the code field disappeared before the code arrived")
        sleep(1)

    enter_code(inputs, found.code)
    log(f"  ✓ Entered the emailed code (message {found.message_id[:12]}…).")
    if mailbox.spec.remember_device and tick_remember_device(page):
        log("  ✓ Ticked 'remember this device'.")
    submit_code(page, inputs)

    end = clock() + finish_seconds
    while clock() < end:
        if logged_in(page.url):
            return OtpOutcome("completed")
        sleep(1)
    return OtpOutcome("rejected", "code entered but the portal did not finish the login")


__all__ = [
    "DEFAULT_CODE_PATTERN", "EmailOtpSpec", "MailUnavailable", "OtpCode",
    "OtpMailbox", "OtpOutcome", "challenge_text_present", "complete_email_otp",
    "confirm_password_submitted", "hide_sunwest_bulletins", "sunwest_pin",
    "extract_code", "find_otp_inputs", "launch_bank_context", "message_time",
    "profile_dir",
]
