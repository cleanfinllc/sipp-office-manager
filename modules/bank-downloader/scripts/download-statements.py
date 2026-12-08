#!/usr/bin/env python3
"""
download_statements.py -- Bank Statement Downloader
====================================================
Downloads monthly bank statements for all entities:
  • Bank 1 — SunWest Bank          : Playwright — encrypted credentials, auto-login; emailed verification code read from the mailbox (core/bank_otp.py)
  • Bank 2 — Farmers & Merchants   : Playwright → Myriad API (htmlhandler.ashx); encrypted credentials
  • Bank 3 — Bluevine              : Playwright — encrypted credentials, auto-login; user handles MFA
  • Bank 4 — NBKC                  : Playwright — encrypted credentials, auto-login; user handles MFA

After all PDFs land in staging, run:
    python rename_statements.py

One-time requirements:
    pip install playwright cryptography pdfplumber
    playwright install chromium

Credential setup (one-time per bank):
    SunWest  : python3 modules/cash-management/scripts/encrypt-sunwest-creds.py  (saves sunwest-creds.json)
    F&M Bank : python scripts\\encrypt-myriad-creds.py        (saves fm-myriad-creds.json)
    Bluevine : python scripts\\encrypt-bluevine-creds.py      (saves bluevine-creds.json)
    NBKC     : python scripts\\encrypt-nbkc-creds.py          (saves nbkc-creds.json)

Usage:
    python download_statements.py                            # all banks, previous month
    python download_statements.py --bank bank_1             # SunWest only
    python download_statements.py --start-date 04-2026      # single month
    python download_statements.py --start-date 01-2026 --end-date 04-2026  # range
    python download_statements.py --dry-run                 # open browser, skip downloads

Attended vs unattended (OPEN_WORK items 7 and 9):
    Every portal here needs a person for MFA. The scheduler sets
    ``SIPP_UNATTENDED=1`` on the runs nobody is watching; set it to ``0`` to
    force the attended behaviour. Unattended, manual-login waits are skipped
    outright rather than burning SW_MANUAL_TIMEOUT (3 min) per bank.

    Exit code: a bank that downloads nothing still exits 0. That is deliberate:
    every failure path hands the statement to a human, and the run summary plus
    ``bank_download_attempts`` say what happened. Only a crash is non-zero (and
    ``run-monthly.py`` then stops before Step 2).

    Display: every launch is headed. With no display Chromium fails at the
    first launch and the run exits non-zero; there is no early refusal by
    design. Do not launch headless — MFA cannot be completed headless.

    stdin: ``pause()`` reads stdin; with none (scheduler, Launch button, the
    containers) it raises ``EOFError`` and continues automatically.

bank-config.json keys that govern skipping:
    banks.<key>.manual_only          bank-level: the portal needs a human.
    banks.<key>.manual_only_reason   why — printed in the run summary.
    banks.<key>.manual_steps         list of automated steps a human does instead
                                     (bank_3: "year"; bank_4: "nav"). Read only when
                                     a human is present; an unattended run never gets
                                     that far.
    accounts_to_download[].disabled  account-level: never attempt.
    accounts_to_download[].disabled_reason  why — printed when the account is skipped.
    accounts_to_download[].skip_auto account-level: prompt for a manual download.
    accounts_to_download[].skip_auto_reason why — printed when auto-download is skipped.

A manual-only bank is a *named skip*, never a failure — the supervisor reads
this script's stdout, and a configured decision must not read as a defect.
"""
import argparse
import base64
import getpass
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ── Force UTF-8 output so Unicode chars print correctly on Windows ────────────
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ── Install playwright if missing ─────────────────────────────────────────────
try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
except ImportError:
    import subprocess
    print("Installing playwright …")
    subprocess.run([sys.executable, "-m", "pip", "install", "playwright",
                    "--break-system-packages", "--quiet"], check=True)
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                   check=True)
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ── Config ────────────────────────────────────────────────────────────────────
SCRIPT_DIR  = Path(__file__).parent          # scripts/
PROJECT_DIR = SCRIPT_DIR.parent              # project root
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
from core import bank_otp
CONFIG_PATH = module_config_path("bank-downloader", "bank-config.json")

with open(CONFIG_PATH, encoding="utf-8") as f:
    CONFIG = json.load(f)

STAGING_DIR = Path(CONFIG["paths"]["staging_dir"])

# Evidence for a human re-deriving a broken vendor selector. Not cleaned between
# runs (main() only unlinks *.pdf from staging) — the point is to still be there
# when someone reads the run summary tomorrow.
DIAG_DIR = Path(CONFIG["paths"].get("diagnostics_dir") or (STAGING_DIR / "_diagnostics"))

# ── Shared credential file locations ─────────────────────────────────────────
# Look in this project first, then the sibling Cash Management project
_CREDS_ENC = PROJECT_DIR.parent.parent / "credentials" / "encrypted"

def _find_file(filename: str) -> Path | None:
    """Search for a config/credential file across known project locations."""
    for d in [SCRIPT_DIR, _CREDS_ENC]:
        p = d / filename
        if p.exists():
            return p
    return None

SUNWEST_CREDS_PATH   = _find_file("sunwest-creds.json")
FM_MYRIAD_CREDS_PATH = _find_file("fm-myriad-creds.json")
BLUEVINE_CREDS_PATH  = _find_file("bluevine-creds.json")
NBKC_CREDS_PATH      = _find_file("nbkc-creds.json")
FM_MYRIAD_LOGIN_URL  = "https://www.myriadsystems.com/estatements/login.aspx?cid=FMCC"

# ── SunWest timing constants (ms) ────────────────────────────────────────────
SW_LOGIN_TIMEOUT    = 60_000
SW_MANUAL_TIMEOUT   = 180_000
SW_DROPDOWN_TIMEOUT = 30_000
SW_BALANCE_TIMEOUT  = 10_000

# ── SunWest Statements page settings ─────────────────────────────────────────
# Confirmed from portal screenshots (2026-05-02):
#   • All SunWest accounts use "Checking Account eStatements" in the Statement dropdown
#   • "In The Past" = "18 months" — covers backfill runs; portal paginates results
_SW_STMT_TYPE = "Checking Account eStatements"
_SW_PERIOD    = "18 months"

# ═══════════════════════════════════════════════════════════════════════════════
# GENERIC HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def prev_month() -> tuple:
    first = date.today().replace(day=1)
    last  = first - timedelta(days=1)
    return last.month, last.year

def month_name(month: int, year: int) -> str:
    return date(year, month, 1).strftime("%B")

def parse_month_range(start_str: str, end_str: str | None) -> list:
    """
    Parse --start-date / --end-date (MM-YYYY) into a list of (month, year) tuples.
    If end_str is None, returns a single-month list.
    """
    def _parse(s: str) -> tuple:
        try:
            mm, yyyy = s.split("-")
            return int(mm), int(yyyy)
        except Exception:
            raise ValueError(
                f"Invalid date {s!r} — use MM-YYYY format, e.g. 04-2026"
            )

    sm, sy = _parse(start_str)
    em, ey = _parse(end_str) if end_str else (sm, sy)

    if (sy, sm) > (ey, em):
        raise ValueError(
            f"--start-date {start_str} is after --end-date {end_str}"
        )

    months = []
    m, y = sm, sy
    while (y, m) <= (ey, em):
        months.append((m, y))
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return months

def pause(msg: str, prompt: str = "Click OK when ready") -> None:
    print(f"\n  ⏸  {msg}", flush=True)
    try:
        input(f"     {prompt}: ")
    except EOFError:
        print("     (non-interactive — continuing automatically)", flush=True)

# ── Attended vs unattended ───────────────────────────────────────────────────

def _unattended() -> bool:
    """True when nobody can act on the browser window this run opens.

    Every bank here needs a human for MFA, so four code paths block for
    ``SW_MANUAL_TIMEOUT`` (three minutes) waiting for one. On a scheduled run
    nobody is there and each of those waits is three minutes of nothing — for
    every bank whose credentials are unconfigured (OPEN_WORK item 9).

    stdin is deliberately **not** the test. The dashboard Launch button runs
    this agent as a subprocess with no stdin while a human is very much at the
    desktop, watching the headed Chromium appear through the X socket
    (CLAUDE.md, *Local Services*). Treating "no stdin" as "no human" would
    break the normal way this agent is run. The scheduler marks the runs nobody
    is watching with ``SIPP_UNATTENDED=1``; a missing display means no one can
    reach the browser however the run was started.
    """
    flag = os.environ.get("SIPP_UNATTENDED", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    if sys.platform.startswith("linux"):
        return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return False

def _skip_manual_login(bank_label: str) -> bool:
    """True when waiting for a human to log in would only burn the timeout.

    Prints a named skip and returns. ``SW_MANUAL_TIMEOUT`` cannot simply be
    lowered to zero for these runs — Playwright reads ``timeout=0`` as *wait
    forever*, the exact opposite — so the wait has to be skipped, not shortened.
    """
    if not _unattended():
        return False
    print(f"  ⊘ {bank_label}: manual login required and this run is unattended — "
          f"skipped without waiting {SW_MANUAL_TIMEOUT // 1000}s.")
    print("    Configure encrypted credentials, or launch it with a human at the browser.")
    return True

def _manual_only_reason(bank_cfg: dict) -> str | None:
    """The configured reason a whole bank is manual-only, or None.

    OPEN_WORK item 7: SunWest's escrow account, NBKC's Statements & Docs nav and
    Bluevine's year picker each need a person to re-derive a vendor selector.
    Falling back to a human is correct; being reported as a *failure* every run
    is not — a run that did exactly what the config asked reads as broken, and a
    real regression then hides in the noise.

    Account-level ``skip_auto`` / ``disabled`` already cover a single account.
    This is the missing bank-level statement.
    """
    if not bank_cfg.get("manual_only"):
        return None
    return bank_cfg.get("manual_only_reason") or "flagged manual_only in bank-config.json"

def _manual_step(bank_cfg: dict, step: str) -> bool:
    """True when a human, not the automation, performs ``step`` for this bank.

    OPEN_WORK item 7: Bluevine's year picker and NBKC's Statements & Docs nav are
    known-broken selectors. Instead of running them, reporting a failure and
    *then* asking a human, a ``manual_steps`` bank hands the step straight to the
    human. The prompt says "manual step", never "failed" — a configured hand-off
    must not read as a defect in the stdout the supervisor reviews.

    Only read when a human is present; an unattended run returns from the login
    skip before this point is reached.
    """
    return step in (bank_cfg.get("manual_steps") or [])

def _account_skip(acct: dict, label: str, period: str, year: int) -> str | None:
    """None to proceed, or the outcome the caller should record and ``continue`` on.

    ``disabled``  — never attempted (prints the reason).
    ``manual``    — skip_auto: a human is asked to download it by hand (pause()).

    Every account loop calls this so ``disabled`` / ``skip_auto`` mean the same
    thing in all four banks. Before this, only SunWest honoured them, although
    the module docstring documents them as general keys.
    """
    entity = acct.get("entity", label)
    if acct.get("disabled"):
        reason = acct.get("disabled_reason", "disabled in config")
        print(f"\n  → {entity}  ({label})  [skipped — {reason}]")
        return "disabled"
    if acct.get("skip_auto"):
        reason = acct.get("skip_auto_reason", "manual download required")
        print(f"\n  → {entity}  ({label})")
        print(f"     ℹ  Skipping auto-download: {reason}")
        pause(
            f"Please manually download the {period} {year} statement for\n"
            f"     {entity} ({label}) to:\n"
            f"     {STAGING_DIR}"
        )
        return "manual"
    return None

# ── Failure evidence ─────────────────────────────────────────────────────────

def _capture_failure(page, label: str) -> list:
    """Screenshot + DOM snapshot so a human can re-derive a broken selector.

    ``Locator.click: Timeout 8000ms exceeded`` names the selector we tried and
    nothing at all about what the portal actually rendered — which is the only
    thing that lets someone write a new one. All three open selector failures in
    OPEN_WORK item 7 were reported that way and each needed a fresh manual
    reproduction before anyone could even see the problem.

    Best effort by construction: a diagnostic that raises would replace the real
    error with its own.
    """
    saved = []
    try:
        DIAG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        safe  = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("_") or "failure"
        base  = DIAG_DIR / f"{stamp}_{safe}"
        try:
            page.screenshot(path=str(base.with_suffix(".png")), full_page=True)
            saved.append(base.with_suffix(".png"))
        except Exception:
            pass
        try:
            base.with_suffix(".html").write_text(page.content(), encoding="utf-8")
            saved.append(base.with_suffix(".html"))
        except Exception:
            pass
        try:
            base.with_suffix(".url.txt").write_text(str(page.url), encoding="utf-8")
        except Exception:
            pass
    except Exception:
        return saved
    if saved:
        print(f"     📸 Evidence: {', '.join(p.name for p in saved)}  →  {DIAG_DIR}")
    else:
        print("     ⚠ Could not capture page evidence (window already gone).")
    return saved

def try_fill(page, selectors: list, value: str) -> bool:
    """Try a list of CSS selectors to fill a field. Returns True on first success."""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(timeout=3_000)
            loc.fill(value)
            return True
        except Exception:
            continue
    return False

def try_click(page, candidates: list, timeout: int = 3_000) -> bool:
    """
    Try clicking the first matching element from a list of (kind, value) pairs.
    kind: 'role+name', 'text', 'css'
    """
    for kind, val in candidates:
        try:
            if kind == "role+name":
                role, name = val
                page.get_by_role(role, name=name).first.click(timeout=timeout)
            elif kind == "text":
                page.get_by_text(val, exact=False).first.click(timeout=timeout)
            elif kind == "css":
                page.locator(val).first.click(timeout=timeout)
            return True
        except Exception:
            continue
    return False

def nav_to_statements(page, labels=None) -> bool:
    """Try common nav patterns to reach a statements / documents section."""
    if labels is None:
        labels = ["eStatements", "Statements", "Documents",
                  "Account Documents", "Statement History"]
    for label in labels:
        if try_click(page, [
            ("role+name", ("tab",    label)),
            ("role+name", ("link",   label)),
            ("role+name", ("button", label)),
            ("text", label),
        ]):
            try:
                page.wait_for_load_state("networkidle", timeout=30_000)
            except Exception:
                print("  ⚠ networkidle timeout — continuing (page may still be usable)")
                try:
                    page.wait_for_selector(
                        "table, .statement-list, [data-testid='statements']",
                        timeout=5_000,
                    )
                except Exception:
                    pass
            time.sleep(1)
            return True
    return False

def download_statement(page, staging: Path, period_label: str) -> Path | None:
    """
    Trigger a PDF download by clicking a link/button matching period_label.
    Captures via Playwright's expect_download(). Returns saved Path or None.
    """
    try:
        with page.expect_download(timeout=15_000) as dl_info:
            if not try_click(page, [
                ("text", period_label),
                ("role+name", ("link",   period_label)),
                ("role+name", ("button", period_label)),
                ("css", "a[href*='statement'], button[aria-label*='download']"),
            ]):
                return None
        dl   = dl_info.value
        dest = staging / dl.suggested_filename
        dl.save_as(str(dest))
        return dest
    except Exception:
        return None

# ═══════════════════════════════════════════════════════════════════════════════
# SUNWEST BANK — Playwright automation
# Confirmed DOM patterns (2026-04-26, from Cash Management project):
#   Account selector : <select> CSS-hidden; use state='attached'
#   Account name     : h2.panel-title  e.g. "MAPELWOOD AVE SOLAR LLC (*3285) DDA"
#   Login flow       : CSI olbanking 3-step — company_id + user_id → Login → password → Login
#   SPA navigation   : page.evaluate() to set sel.value + dispatch 'change' event
# ═══════════════════════════════════════════════════════════════════════════════

def _master_password(env_var: str, bank_label: str) -> str | None:
    """Master password from the environment, prompting only if a human is present.

    The dashboard runs this agent as a subprocess with no stdin, so
    ``getpass.getpass()`` raised EOFError. That aborted the remaining banks
    *after* SunWest had already downloaded and filed five statements, and the
    traceback made a partly-successful run read as a hard HIGH-risk failure
    (run #1032).

    An unconfigured bank is a named skip, not a crash: the run continues, the
    remaining banks are attempted, and the summary says which were skipped and
    exactly what to set.
    """
    pwd = os.environ.get(env_var, "")
    if pwd:
        return pwd
    stdin = getattr(sys, "stdin", None)
    if stdin is None or not stdin.isatty():
        print(f"  \u2298 {bank_label}: skipped -- {env_var} is not set and there is "
              "no terminal to prompt from.")
        print(f"    Set {env_var} in .env.local to enable this bank.")
        return None
    return getpass.getpass(f"  {bank_label} master password: ")


def _sw_load_credentials() -> dict | None:
    """Decrypt SunWest credentials from sunwest-creds.json (Fernet/PBKDF2)."""
    if not SUNWEST_CREDS_PATH:
        return None
    try:
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes
    except ImportError:
        print("  ⚠ cryptography not installed — run: pip install cryptography")
        return None

    with open(SUNWEST_CREDS_PATH, encoding="utf-8") as f:
        payload = json.load(f)

    salt   = base64.b64decode(payload["salt"])
    token  = payload["token"].encode()
    master = _master_password("SUNWEST_MASTER_PWD", "SunWest")
    if master is None:
        return None

    try:
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000
        )
        key = base64.urlsafe_b64encode(kdf.derive(master.encode()))
        return json.loads(Fernet(key).decrypt(token).decode())
    except Exception:
        print("  ✗ Wrong master password or corrupted credentials file.")
        print("    Re-run: python3 modules/cash-management/scripts/encrypt-sunwest-creds.py")
        return None

def _sw_click_login_button(page, step: str) -> bool:
    """Click the login form's Login button once it is ENABLED.

    Measured 2026-10-20 (logs/sunwest-login-probe): the new Angular login form
    disables Login until its validators run after the input event. The old
    raw JS ``btn.click()`` fired immediately after the fill, hit the disabled
    button, did nothing, and the 60 s wait then expired into manual mode —
    although the same credentials log in fine when the click waits a beat.
    A Playwright locator click waits for enabled by itself.
    """
    try:
        btn = page.get_by_role(
            "button", name=re.compile(r"^\s*(login|sign ?in|continue|next)\s*$", re.I)).first
        btn.wait_for(state="visible", timeout=5_000)
        try:
            page.wait_for_function(
                "b => !b.disabled && b.getAttribute('aria-disabled') !== 'true'",
                arg=btn.element_handle(), timeout=5_000)
        except Exception:
            pass
        btn.click(timeout=5_000)
        return True
    except Exception as exc:
        print(f"  ⚠ Login button ({step}) via locator failed ({exc}) — JS click fallback")
        try:
            return bool(page.evaluate("""
            () => {
                const btns = Array.from(document.querySelectorAll('button, input[type="submit"]'));
                const btn = btns.find(b => /login|sign.?in|submit|next|continue/i.test(b.innerText || b.value || '')) || btns[0];
                if (btn) { btn.click(); return true; }
                return false;
            }"""))
        except Exception:
            return False


def _sw_logged_in(url: str) -> bool:
    """The portal left its /auth pages (login, password, verification)."""
    return "auth" not in url and "login" not in url.lower()


def _sw_otp_mailbox(bank: dict):
    """(mailbox, ids already present) for SunWest's emailed login code.

    Read BEFORE the password is submitted, so only a code that arrives after
    it can be used. ``(None, None)`` when ``otp_email`` is not configured;
    ``(mailbox, None)`` when the mailbox cannot be read (the login then falls
    back to a human at the window, or a named unattended failure).
    """
    spec = bank_otp.EmailOtpSpec.from_config(bank.get("otp_email"))
    if spec is None:
        print("  ℹ  No otp_email configured for SunWest — an emailed code must be typed by hand.")
        return None, None
    box = bank_otp.OtpMailbox(spec)
    try:
        return box, box.snapshot()
    except bank_otp.MailUnavailable as exc:
        print(f"  ⚠ Cannot read the verification-code mailbox: {exc}")
        return box, None


def _sw_auto_login(page, creds: dict) -> bool:
    """
    CSI olbanking 3-step login via page.evaluate() (Ember.js compatible):
      Step 1: Company ID + User ID fields → click Login button
      Step 2: Password field appears → fill → click Login
    Returns True on success.
    """
    print("  Auto-login: filling credentials …")
    try:
        page.wait_for_selector('input', state='attached', timeout=15_000)

        # Step 1: Company ID + User ID
        page.evaluate("""
        (c) => {
            const cSels = [
                'input[name*="company" i]', 'input[placeholder*="company" i]',
                'input[id*="company" i]',
            ];
            const uSels = [
                'input[name*="user" i]', 'input[placeholder*="user" i]',
                'input[id*="user" i]',
            ];
            const fill = (sels, val) => {
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.offsetParent !== null) {
                        el.focus(); el.value = val;
                        el.dispatchEvent(new Event('input',  {bubbles: true}));
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                        return true;
                    }
                }
                return false;
            };
            if (!fill(cSels, c.company_id) || !fill(uSels, c.user_id)) {
                // Fallback: fill first two visible text inputs in order
                const inputs = Array.from(document.querySelectorAll(
                    'input[type="text"], input:not([type="password"]):not([type="hidden"])'
                )).filter(el => el.offsetParent !== null);
                if (inputs[0]) {
                    inputs[0].value = c.company_id;
                    inputs[0].dispatchEvent(new Event('input', {bubbles: true}));
                }
                if (inputs[1]) {
                    inputs[1].value = c.user_id;
                    inputs[1].dispatchEvent(new Event('input', {bubbles: true}));
                }
            }
        }
        """, {"company_id": creds["company_id"], "user_id": creds["user_id"]})
        _sw_click_login_button(page, "step 1")

        # Step 2: Password screen (/auth/verification)
        page.wait_for_selector(
            'input[type="password"]', state='visible', timeout=10_000
        )
        page.locator('input[type="password"]').first.fill(bank_otp.sunwest_pin(creds))
        page.wait_for_timeout(500)     # let the form's validators enable Login
        _sw_click_login_button(page, "step 2")
        # The click can be silently ignored (2026-12-02); confirm the page moved.
        if not bank_otp.confirm_password_submitted(page, _sw_logged_in):
            return False
        print("  ✓ Credentials submitted.")
        return True

    except Exception as exc:
        print(f"  ✗ Auto-login error: {exc}")
        return False

def _sw_navigate_to_accounts(page) -> bool:
    """
    Click the Accounts nav link and wait for the CSS-hidden <select> to attach.
    (SPA routing: URL changes to /accounts; select is hidden via CSS but present in DOM.)
    """
    time.sleep(1)
    try:
        link = page.get_by_role("link", name="Accounts")
        if link.count() > 0:
            link.first.click()
        else:
            page.click('a[href*="/accounts"]')
    except Exception as e:
        print(f"  ⚠ Could not click Accounts link: {e}")

    try:
        page.wait_for_url(lambda url: "/accounts" in url, timeout=15_000)
    except Exception:
        pass

    print("  Waiting for account dropdown …")
    try:
        page.wait_for_selector('select', state='attached', timeout=SW_DROPDOWN_TIMEOUT)
        return True
    except PWTimeout:
        return False

def _sw_get_account_options(page) -> list:
    """Return [{value, text}] for all non-empty <select> options."""
    return page.evaluate("""
    () => {
        const sel = document.querySelector('select');
        if (!sel) return [];
        return Array.from(sel.options)
            .filter(o => o.value !== '')
            .map(o => ({value: o.value, text: o.text.trim()}));
    }
    """)

def _sw_select_account(page, acct_id: str) -> None:
    """
    Set the CSS-hidden <select> to acct_id and dispatch a change event.
    Waits for the Ember.js SPA URL to update.
    """
    page.evaluate(f"""
    () => {{
        const sel = document.querySelector('select');
        if (!sel) return;
        sel.value = '{acct_id}';
        sel.dispatchEvent(new Event('change', {{bubbles: true}}));
    }}
    """)
    try:
        page.wait_for_url(
            lambda url, aid=acct_id: aid in url,
            timeout=SW_BALANCE_TIMEOUT,
        )
    except Exception:
        pass
    time.sleep(0.8)

# The statements page moved: /smallbusiness/statements (confirmed 2026-05) is
# now /smallbusiness/app/statements (measured 2026-10-20). The nav helper below
# tolerated that ("/statements" in url), but the per-account "reset to the
# clean statements page" rebuilt the URL from the LOGIN url by string
# replacement, never matched the page the nav had landed on, and navigated to
# the stale path — which the portal answers with a redirect to /app/dashboard.
# Every dropdown lookup then failed on the dashboard, for all six accounts
# (run of 2026-10-20: six evidence captures, all at /smallbusiness/app/dashboard).
_SW_STATEMENTS_PATH = "/smallbusiness/app/statements"


def _sw_clean_url(url: str) -> str:
    """A page URL without its #hash (the [>] overlay appends '#false') or slash."""
    return (url or "").split("#", 1)[0].rstrip("/")


def _sw_statements_url(landed_url: str | None, login_url: str) -> str:
    """The URL to return to between accounts.

    Prefer the page the Statements nav actually landed on; fall back to the
    current known path under the login URL's origin. Never derive it by string
    replacement on the login path — that is what went stale.
    """
    if landed_url and "/statements" in landed_url:
        return _sw_clean_url(landed_url)
    base = login_url.split("/smallbusiness/", 1)[0].rstrip("/")
    return base + _SW_STATEMENTS_PATH


def _sw_on_statements_page(page_url: str, stmts_url: str) -> bool:
    return _sw_clean_url(page_url) == _sw_clean_url(stmts_url)


def _sw_navigate_to_statements_page(page) -> bool:
    """
    Click 'Statements' in the left nav → wait for a /statements URL.
    Confirmed URL: /smallbusiness/statements (2026-05), /smallbusiness/app/statements (2026-10).
    """
    try:
        page.get_by_role("link", name="Statements").first.click(timeout=10_000)
    except Exception:
        try:
            page.locator('a[href*="statements"]').first.click(timeout=5_000)
        except Exception as e:
            print(f"  ⚠ Could not click Statements nav link: {e}")
            return False
    try:
        page.wait_for_url(lambda url: "/statements" in url, timeout=15_000)
    except Exception:
        pass
    time.sleep(1.5)
    return "/statements" in page.url

# ── SunWest statements form: @ng-select/ng-select widgets (measured 2026-10-20) ──
#
# The form is three Angular ng-select widgets — no <select>, no Select2:
#   <label for="select-xxxx">Statement | In The Past | Account</label>
#   <ng-select appendto="body" ...> containing the combobox input #select-xxxx
# Options live in an <ng-dropdown-panel> appended to <body> and are rendered
# only while the panel is open; the second and third widgets carry
# ng-select-disabled until the previous one is set, and Search is disabled
# until all three are. The Select2 / hidden-<select> code below is kept as the
# fallback for the previous markup.

def _sw_ng_select_for_label(page, label_text: str):
    """The ng-select whose <label> reads ``label_text``, or None."""
    try:
        lab = page.locator("label", has_text=re.compile(rf"^\s*{re.escape(label_text)}\s*$"))
        if lab.count() == 0:
            return None
        input_id = lab.first.get_attribute("for")
        if not input_id:
            return None
        ng = page.locator(f"ng-select:has(#{input_id})")
        return ng.first if ng.count() else None
    except Exception:
        return None


def _sw_pick_option(texts: list, matcher) -> int | None:
    """Index of the first option whose text satisfies ``matcher`` (skipping the
    placeholder), or None."""
    for i, t in enumerate(texts):
        t = (t or "").strip()
        if not t or t.lower().startswith("make a selection"):
            continue
        if matcher(t):
            return i
    return None


def _sw_ng_select_choose(page, label_text: str, matcher, describe: str) -> str | None:
    """Open the ng-select labelled ``label_text`` and click the first option
    ``matcher`` accepts. Returns the chosen text, or None after printing the
    options that WERE offered — the next log then shows the real labels."""
    ng = _sw_ng_select_for_label(page, label_text)
    if ng is None:
        print(f"     ⚠ {label_text}: ng-select not found")
        return None
    try:
        page.wait_for_function(
            "el => !el.classList.contains('ng-select-disabled')",
            arg=ng.element_handle(), timeout=10_000)
    except Exception:
        print(f"     ⚠ {label_text}: still disabled (previous selection not applied?)")
    ng.locator(".ng-select-container").click(timeout=5_000)
    panel = page.locator("ng-dropdown-panel").last
    panel.wait_for(state="visible", timeout=5_000)
    page.wait_for_timeout(300)
    opts = panel.locator(".ng-option")
    texts = [t.strip() for t in opts.all_inner_texts()]
    idx = _sw_pick_option(texts, matcher)
    if idx is None:
        print(f"     ⚠ {label_text}: no option matched {describe}; offered: {texts}")
        page.keyboard.press("Escape")
        return None
    opts.nth(idx).click(timeout=5_000)
    time.sleep(0.4)
    print(f"     {label_text} → {texts[idx]}")
    return texts[idx]


def _sw_set_statement_type(page, stmt_type: str) -> bool:
    """
    Set the Statement type dropdown to stmt_type.
    Tries native <select> JS approach first, then click-based for custom dropdowns.
    """
    if _sw_ng_select_for_label(page, "Statement") is not None:
        want = stmt_type.strip().lower()
        chosen = _sw_ng_select_choose(
            page, "Statement",
            lambda t: want in t.lower() or ("estatement" in t.lower() and "checking" in t.lower()),
            repr(stmt_type))
        return chosen is not None
    # Try native select (works if CSI olbanking uses a hidden <select> underneath)
    try:
        result = page.evaluate("""
        (target) => {
            const selects = Array.from(document.querySelectorAll('select'));
            for (const sel of selects) {
                const opts = Array.from(sel.options);
                if (opts.some(o => /eStatement|Checking Account/i.test(o.text))) {
                    const match = opts.find(o =>
                        o.text.trim() === target || o.text.trim().includes(target)
                    );
                    if (match) {
                        sel.value = match.value;
                        sel.dispatchEvent(new Event('change', {bubbles: true}));
                        return {ok: true, opt: match.text.trim()};
                    }
                    return {ok: false, opts: opts.map(o => o.text.trim())};
                }
            }
            return {ok: false, opts: []};
        }
        """, stmt_type)
        if result.get("ok"):
            print(f"     Statement type → {result['opt']}")
            return True
        if result.get("opts"):
            print(f"     Statement select options: {result['opts']}")
    except Exception:
        pass

    # Click-based fallback: click first visible dropdown toggle, then the option
    try:
        dd = page.locator(
            '[class*="selectize-input"], [class*="chosen-single"], '
            '[class*="select2-selection"], .dropdown-toggle'
        ).first
        dd.click(timeout=5_000)
        time.sleep(0.4)
        page.get_by_text(stmt_type, exact=True).first.click(timeout=5_000)
        print(f"     Statement type set via click: {stmt_type}")
        return True
    except Exception as e:
        print(f"     ⚠ Statement type click fallback failed: {e}")
        return False

def _sw_set_period(page, period: str) -> bool:
    """Set the 'In The Past' Select2 dropdown (2nd Select2 on the statements page).
    Confirmed via Playwright codegen: click the Select2 trigger link, then click the option.
    Select2 order: [0]=StatementType, [1]=Period, [2]=Account.
    """
    if _sw_ng_select_for_label(page, "In The Past") is not None:
        want = period.strip().lower()
        digits = re.sub(r"\D", "", period)
        chosen = _sw_ng_select_choose(
            page, "In The Past",
            lambda t: want in t.lower() or (digits and digits in t),
            repr(period))
        return chosen is not None
    try:
        containers = page.locator('.select2-container')
        n = containers.count()
        if n < 2:
            print(f"     ⚠ Period Select2 not found (only {n} container(s) on page)")
            return False
        containers.nth(1).get_by_role("link").click(timeout=5_000)
        time.sleep(0.5)
        # Select2 renders options as <li> in .select2-results — try multiple selectors
        clicked = False
        for sel in [
            f'.select2-results li:has-text("{period}")',
            f'.select2-drop li:has-text("{period}")',
            f'ul.select2-results li:has-text("{period}")',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=2_000):
                    loc.click(timeout=3_000)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            # Last resort: role=option (works when Select2 adds aria roles)
            page.get_by_role("option", name=period).click(timeout=5_000)
        print(f"     Period → {period}")
        return True
    except Exception as e:
        print(f"     ⚠ _sw_set_period error: {e}")
        return False

def _sw_set_account(page, last4: str) -> bool:
    """
    Set the Account dropdown to the account matching last4.

    Confirmed: custom dropdown with embedded search box.
    Option format: "ENTITY NAME... (*XXXX)"
    Accounts visible (confirmed 2026-05-15):
      *3278 Corporate, *4848 Entity6, *3285 Entity3 (checking),
      *3376 Entity3 (escrow), *4855 Entity4 (inverter), *4876 Entity4 (checking)
    """
    if _sw_ng_select_for_label(page, "Account") is not None:
        chosen = _sw_ng_select_choose(
            page, "Account",
            lambda t: f"*{last4}" in t or f"({last4})" in t or t.rstrip(")").endswith(last4),
            f"*{last4}")
        return chosen is not None
    # Try native select first (underlying hidden <select>)
    # Note: \\* in Python string → \* in JS regex (escaped asterisk)
    try:
        result = page.evaluate("""
        (last4) => {
            const selects = Array.from(document.querySelectorAll('select'));
            for (const sel of selects) {
                const opts = Array.from(sel.options);
                if (opts.some(o => /[*]\\d{4}/.test(o.text))) {
                    const match = opts.find(o =>
                        o.text.includes('*' + last4) ||
                        o.text.includes('(' + last4 + ')')
                    );
                    if (match) {
                        sel.value = match.value;
                        sel.dispatchEvent(new Event('change', {bubbles: true}));
                        return {ok: true, opt: match.text.trim()};
                    }
                    return {
                        ok: false,
                        available: opts.map(o => o.text.trim()).filter(t => /[*]\\d{4}/.test(t))
                    };
                }
            }
            return {ok: false, available: []};
        }
        """, last4)
        if result.get("ok"):
            print(f"     Account → {result['opt']}")
            return True
        avail = result.get("available", [])
        if avail:
            print(f"     Available accounts in select: {avail}")
    except Exception:
        pass

    # Click-based fallback:
    # 1) Click the Account dropdown to open it (it has an embedded search box)
    # 2) Type last4 to filter
    # 3) Click the matching option
    try:
        # The Account dropdown is the 3rd control; find it by locating
        # the element that currently shows a (*XXXX) pattern
        acct_dd = page.locator(
            '[class*="selectize-input"]:has-text("*"), '
            '[class*="chosen-single"]:has-text("*"), '
            '[class*="select2-selection__rendered"]:has-text("*"), '
            'button:has-text("*")'
        ).first
        acct_dd.click(timeout=5_000)
        time.sleep(0.5)

        # Type in the search box to filter
        page.keyboard.type(last4, delay=80)
        time.sleep(0.8)

        # Click the option that contains *last4
        page.locator(f'li:has-text("*{last4}"), [class*="option"]:has-text("*{last4}")').first.click(timeout=5_000)
        print(f"     Account *{last4} set via click+search")
        return True
    except Exception as e:
        print(f"     ⚠ Account dropdown click fallback failed: {e}")
        return False

def _sw_click_search(page) -> bool:
    """Click the Search button — Playwright locators then JS force-click."""
    for sel in [
        lambda: page.get_by_role("button", name="Search").first.click(timeout=5_000),
        lambda: page.locator('button:has-text("Search")').first.click(timeout=5_000),
        lambda: page.locator('input[value="Search"]').first.click(timeout=5_000),
        lambda: page.locator('button[type="submit"]').first.click(timeout=5_000),
    ]:
        try:
            sel()
            time.sleep(2.5)
            return True
        except Exception:
            continue
    # JS force-click fallback
    try:
        clicked = page.evaluate("""
        () => {
            const btns = Array.from(document.querySelectorAll(
                'button, input[type="submit"], input[type="button"], a[role="button"]'
            ));
            const sb = btns.find(b => /search|go|submit|find/i.test(b.innerText || b.value || ''));
            if (sb) { sb.click(); return true; }
            return false;
        }
        """)
        if clicked:
            time.sleep(2.5)
            return True
    except Exception:
        pass
    print("     ⚠ Could not click Search button")
    return False

# ── SunWest results: AG Grid (measured 2026-10-20) ──────────────────────────
# Search results render in an AG Grid: rows are div[role="row"].ag-row with the
# date in [col-id="displayDate"] (MM/DD/YYYY), sorted ASCENDING, ten per page
# ("Showing 1 - 10 of 18 results"), paged by div.ag-paging-button
# [aria-label="Next Page"] (disabled via .ag-disabled). The newest statement is
# therefore on the LAST page, which the old <tr> scan + "Next" link never
# reached: it saw zero rows and reported "search returned 0 results". The
# legacy <tr> table and its DataTables "Next" link are kept as fallbacks.
_SW_ROW_SELECTOR = 'tr, div[role="row"].ag-row'
_SW_ROWS_JS = """
() => Array.from(document.querySelectorAll('tr, div[role="row"].ag-row'))
           .map(r => (r.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 180))
           .filter(t => /\\d{2}\\/\\d{2}\\/\\d{4}/.test(t))
"""


def _sw_wait_rows_change(page, before, seconds: float = 4.0) -> None:
    for _ in range(int(seconds / 0.2)):
        time.sleep(0.2)
        try:
            if page.evaluate(_SW_ROWS_JS) != before:
                return
        except Exception:
            return


def _sw_ag_next_page(page) -> bool | None:
    """Advance the SunWest results. True = clicked, False = already on the last
    page, None = no grid pager found (caller falls back to the legacy link).

    The grid's own paging panel (div[aria-label="Next Page"]) is rendered but
    ag-hidden — Playwright refused it with "element is not visible" on every
    account (2026-10-20). The VISIBLE pager is the portal's footer
    ul.pagination: li#statementsTable_next holds a <button>Next</button> when
    there is a next page and a <span aria-disabled="true"> when there is not.
    """
    # 1. The visible footer pager.
    try:
        nxt = page.locator("#statementsTable_next")
        if nxt.count():
            if nxt.locator('span[aria-disabled="true"]').count() or \
                    "disabled" in (nxt.get_attribute("class") or ""):
                return False
            btn = nxt.locator("button").first
            if btn.count():
                before = page.evaluate(_SW_ROWS_JS)
                btn.click(timeout=5_000)
                _sw_wait_rows_change(page, before)
                return True
    except Exception as exc:
        print(f"     ⚠ footer pager Next failed: {exc}")
    # 2. AG Grid's own pager, only when its panel is actually visible.
    try:
        ag = page.locator('[aria-label="Next Page"]').first
        if ag.count() and ag.is_visible():
            cls = ag.get_attribute("class") or ""
            if "ag-disabled" in cls or ag.get_attribute("aria-disabled") == "true":
                return False
            before = page.evaluate(_SW_ROWS_JS)
            ag.click(timeout=5_000)
            _sw_wait_rows_change(page, before)
            return True
    except Exception as exc:
        print(f"     ⚠ AG Grid Next Page failed: {exc}")
    return None


def _sw_next_page(page) -> bool:
    """Click the Next page control in the SunWest results table. Returns True if clicked."""
    ag = _sw_ag_next_page(page)
    if ag is not None:
        return ag
    try:
        loc = page.get_by_role("link", name="Next ")
        if loc.is_visible(timeout=2_000) and loc.is_enabled(timeout=2_000):
            loc.click(timeout=5_000)
            try:
                page.wait_for_selector('div.blockUI, div.blockOverlay',
                                       state='hidden', timeout=8_000)
            except Exception:
                time.sleep(1.5)
            return True
    except Exception:
        pass
    return False

def _sw_row_action_button(page, row):
    """The [>] / "View Document" button for a results row.

    AG Grid renders pinned columns in a SEPARATE row container: the row that
    carries the date (ag-center-cols-container) has no button at all, and the
    actions cell lives in a parallel div[role="row"] with the same row-index
    in ag-pinned-right-cols-container (measured 2026-10-20: every center row
    0 buttons, every pinned-right row 1). Searching the date row for a button
    therefore resolved to nothing and scroll_into_view timed out after 30 s on
    all six accounts. Address the button by row-index; legacy <tr> tables keep
    the last-button-in-row rule.
    """
    idx = None
    try:
        idx = row.get_attribute("row-index")
    except Exception:
        pass
    if idx is not None:
        for sel in (f'div[role="row"].ag-row[row-index="{idx}"] button[aria-label="View Document"]',
                    f'div[role="row"].ag-row[row-index="{idx}"] button'):
            loc = page.locator(sel)
            if loc.count():
                return loc.first
    return row.locator("button, [role='button'], a[href]").last


def _sw_dismiss_open_modal(page) -> bool:
    """Close a document modal left open (e.g. by a manual download during a
    pause). An open app-obs-modal-dialog intercepts every pointer event, so
    the next account's dropdown click times out against it (2026-10-20,
    account *3278). Returns True if something was closed."""
    try:
        body = page.locator("app-obs-modal-dialog .modal-body")
        if body.count() == 0 or not body.first.is_visible():
            return False
        for sel in ('app-obs-modal-dialog button[aria-label="Close"]',
                    'app-obs-modal-dialog button:has-text("Close")',
                    'app-obs-modal-dialog .close'):
            btn = page.locator(sel)
            if btn.count():
                btn.first.click(timeout=3_000)
                break
        else:
            page.keyboard.press("Escape")
        time.sleep(0.5)
        print("     ℹ closed a document modal that was still open")
        return True
    except Exception:
        return False


def _sw_download_statement_for_month(page, staging: Path,
                                      month: int, year: int) -> Path | None:
    """
    Find the result row for target month/year, click [>], then download.

    Confirmed flow (2026-05-02):
      • Statement Date: MM/DD/YYYY end-of-month (e.g. 04/30/2026)
      • Rows end with "action" (the [>] button's text/label)
      • [>] opens a "View Document" modal with an embedded PDF viewer
      • The viewer toolbar has a download icon (↓) — clicking it triggers the save

    Uses a single expect_download context wrapping the entire click sequence so
    it catches the download however it's triggered (directly or via modal).
    """
    import calendar
    last_day     = calendar.monthrange(year, month)[1]
    target_dates = [f"{month:02d}/{d:02d}/{year}" for d in range(last_day, last_day - 5, -1)]

    # ── Scan pages until target month found (portal paginates with 18-month range) ─
    _GET_ROWS = _SW_ROWS_JS
    matched_date = None
    for pg in range(1, 6):   # scan up to 5 pages
        rows = page.evaluate(_GET_ROWS)
        if not rows and pg == 1:
            print("     ⚠ No result rows found (search returned 0 results).")
            return None
        print(f"     Page {pg}: {len(rows)} row(s):")
        for r in rows:
            print(f"       {r}")
        matched_date = next((d for d in target_dates if any(d in r for r in rows)), None)
        if matched_date:
            break
        if not _sw_next_page(page):
            print(f"     ⚠ No more pages after page {pg}.")
            break

    if not matched_date:
        print(f"     ⚠ No row for {month_name(month, year)} {year}. Checked: {target_dates}")
        return None
    print(f"     Matched: {matched_date} — clicking [>] …")

    # ── Find the row button via Playwright locator (more reliable than JS click) ─
    row_loc = page.locator(_SW_ROW_SELECTOR).filter(has_text=matched_date)
    if row_loc.count() == 0:
        print(f"     ⚠ Playwright could not locate row containing '{matched_date}'")
        return None

    row_btn = _sw_row_action_button(page, row_loc.first)

    # ── Download selectors for the SunWest View Document modal ───────
    # Confirmed (2026-05-02): Bootstrap modal with Close / Print / Download buttons.
    # The Download button has no id/title/aria-label — matched only by text content.
    # Selector list ordered: most-specific first, enumeration fallback last.
    dl_selectors = [
        'button:has-text("Download")',          # confirmed: Bootstrap modal footer button
        'app-obs-modal-dialog button:has(mat-icon:has-text("download"))',
        'app-obs-modal-dialog button:has(mat-icon:has-text("file_download"))',
        'app-obs-modal-dialog button:has(mat-icon:has-text("save_alt"))',
        'app-obs-modal-dialog a[download]',
        '[title*="Download" i]',
        '[aria-label*="Download" i]',
        'button#download',
        'a#download',
        '[data-l10n-id="download"]',
        'button[class*="download" i]',
        'a[class*="download" i]',
        'a[download]',
        '.toolbarButton.download',
        '#download',
    ]

    # ── Wait for any blockUI overlay to clear (appears after Next-page navigation) ─
    try:
        page.wait_for_selector('div.blockUI, div.blockOverlay',
                               state='hidden', timeout=8_000)
    except Exception:
        pass

    # ── Wrap entire [>] click + modal download click in one expect_download ──
    try:
        with page.expect_download(timeout=45_000) as dl_info:

            # Click the [>] action button — use JS click to bypass blockUI overlay
            # that persists after Next-page navigation on paginated results.
            row_btn.scroll_into_view_if_needed()
            try:
                row_btn.evaluate("el => el.click()")
            except Exception:
                row_btn.click(timeout=10_000)

            # The modal opens and URL changes to #false.
            # Wait for the URL hash change as the modal signal.
            modal_open = False
            try:
                page.wait_for_url(lambda url: "#" in url, timeout=8_000)
                modal_open = True
                time.sleep(1.5)   # let the PDF render in the viewer
                print(f"     Modal open (URL: {page.url}) — locating download icon …")
            except Exception:
                # Also try element-based detection
                try:
                    page.wait_for_selector(
                        'app-obs-modal-dialog .modal-body, [class*="modal-body"], [class*="overlay"]',
                        state="visible", timeout=5_000
                    )
                    modal_open = True
                    time.sleep(1.5)
                    print("     View Document modal detected.")
                except Exception:
                    print("     ⚠ Modal not confirmed — attempting download selectors anyway.")
                    time.sleep(2)

            # Try each download selector
            clicked_dl = False
            for sel in dl_selectors:
                try:
                    page.locator(sel).first.click(timeout=3_000)
                    clicked_dl = True
                    print(f"     Clicked download via: {sel}")
                    break
                except Exception:
                    continue

            if not clicked_dl:
                # Enumerate ALL buttons/links visible in the page and log them
                # so we can identify the correct selector on the next test run
                all_btns = page.evaluate("""
                () => Array.from(document.querySelectorAll('button, a[href], [role="button"]'))
                           .filter(el => el.offsetParent !== null)
                           .map(el => ({
                               tag:   el.tagName,
                               id:    el.id || '',
                               title: el.title || '',
                               label: el.getAttribute('aria-label') || '',
                               cls:   el.className.slice(0, 60),
                               text:  (el.innerText || '').trim().slice(0, 40),
                           }))
                """)
                print(f"     ⚠ No download selector matched. Visible buttons ({len(all_btns)}):")
                for b in all_btns:
                    print(f"       [{b['tag']}] id={b['id']!r} title={b['title']!r} "
                          f"label={b['label']!r} text={b['text']!r} cls={b['cls']!r}")
                print("     ⚠ Download may not trigger — check output above to add correct selector")

        dl   = dl_info.value
        stem = dl.suggested_filename or f"SunWest_{month:02d}_{year}.pdf"
        dest = staging / stem
        i    = 2
        while dest.exists():
            p    = Path(stem)
            dest = staging / f"{p.stem}_{i}{p.suffix}"
            i   += 1
        dl.save_as(str(dest))
        print(f"     ✓  Saved: {dest.name}")

        # Close modal if still open
        try:
            page.keyboard.press("Escape")
            time.sleep(0.5)
        except Exception:
            pass

        return dest

    except Exception as exc:
        print(f"     ✗ Download failed: {exc}")
        try:
            page.keyboard.press("Escape")
            time.sleep(0.5)
        except Exception:
            pass
        return None

def download_sunwest(page, accounts: list, month: int, year: int,
                     dry_run: bool, first_run: bool = True) -> list:
    """
    Download SunWest statements for all accounts via the Statements and Reports page.

    Confirmed flow (2026-05-02):
      1. Login at /smallbusiness/auth
      2. Navigate to /smallbusiness/statements (left nav: Statements)
      3. For each account:
         a. Set Statement dropdown → "Checking Account eStatements"
         b. Set In The Past → "6 months"
         c. Set Account → matching (*XXXX) option
         d. Click Search
         e. Find row with end-of-month date (MM/DD/YYYY)
         f. Click [>] → View Document modal → click download icon
    """
    bank   = CONFIG["banks"]["bank_1"]
    period = month_name(month, year)
    print(f"\n{'═'*60}")
    print(f"  SunWest Bank — {period} {year}")
    print(f"{'═'*60}")

    # ── Load credentials ───────────────────────────────────────────
    creds = _sw_load_credentials()
    auto  = creds is not None
    print(f"  Mode: {'automated login (encrypted credentials)' if auto else 'manual login'}")
    print()

    # ── Login (first month only — session persists across months) ─────
    if first_run:
        page.goto(bank["login_url"])

        otp_reason = None
        if auto:
            otp_box, known_ids = _sw_otp_mailbox(bank)
            submitted_at = datetime.now(timezone.utc)
            _sw_auto_login(page, creds)
            otp = bank_otp.complete_email_otp(
                page, otp_box, known_ids=known_ids, since=submitted_at,
                logged_in=_sw_logged_in)
            if otp.logged_in:
                print("  ✓ Login successful"
                      + (" (emailed verification code entered)." if otp.status == "completed" else "."))
            elif otp.status == "no_prompt":
                # Neither finished nor a recognisable challenge yet — give the
                # portal (or a human at the window) the old window to finish.
                print(f"  Waiting for login (up to {SW_LOGIN_TIMEOUT//1000}s) …")
                print("  Complete any verification step if prompted.")
                try:
                    page.wait_for_url(_sw_logged_in, timeout=SW_LOGIN_TIMEOUT)
                    print("  ✓ Login successful.")
                except PWTimeout:
                    print("  ✗ Auto-login timed out — switching to manual mode.")
                    _capture_failure(page, "sunwest-login")
                    otp_reason = "login did not complete" + (f" ({otp.detail})" if otp.detail else "")
                    auto = False
            else:
                otp_reason = f"verification code: {otp.status}" + (f" — {otp.detail}" if otp.detail else "")
                print(f"  ✗ SunWest {otp_reason}")
                _capture_failure(page, f"sunwest-otp-{otp.status}")
                auto = False

        if not auto:
            if _skip_manual_login("SunWest"):
                _record_login_failure(bank["name"], month, year,
                                      f"unattended: {otp_reason or 'manual login required'}")
                return []
            print(f"  Browser: {bank['login_url']}")
            print()
            print("  ─────────────────────────────────────────────────────────")
            print("  ACTION REQUIRED: Log into SunWest in the browser window.")
            print("    1. Enter Company ID and User ID → click Login")
            print("    2. Enter Password → submit")
            print("    3. Enter the verification code SunWest emails you, and tick")
            print("       'remember this device' if offered (this browser profile is kept)")
            print("  ─────────────────────────────────────────────────────────")
            print(f"  Waiting up to {SW_MANUAL_TIMEOUT//1000}s …", flush=True)
            try:
                page.wait_for_url(_sw_logged_in, timeout=SW_MANUAL_TIMEOUT)
                print("  ✓ Login detected.")
            except PWTimeout:
                print("  ✗ Login timed out — aborting SunWest.")
                _record_login_failure(bank["name"], month, year, "login timed out")
                return []

    if dry_run:
        print("  [DRY RUN] Skipping downloads.")
        return []

    # ── Navigate to Statements and Reports page ────────────────────
    print("\n  Navigating to Statements and Reports page …")
    if not _sw_navigate_to_statements_page(page):
        pause(
            "Could not auto-navigate. Please click 'Statements' in the left nav.",
            "Press Enter once the Statements and Reports page is loaded …"
        )
    print(f"  URL: {page.url}")

    # Base statements URL — we return here after every download to reset page state.
    # Clicking [>] changes the URL to #false (overlay/modal hash); navigating back
    # ensures the Search button and dropdowns are in a clean state for the next account.
    sw_stmts_url = _sw_statements_url(page.url, bank["login_url"])

    downloaded = []

    for acct in accounts:
        entity    = acct["entity"]
        acct_disp = acct.get("acct_display") or acct.get("acct", "?")
        last4     = acct.get("acct_last4") or acct_disp[-4:]
        stmt_type = acct.get("stmt_type", _SW_STMT_TYPE)

        # disabled / skip_auto: one shared helper, so all four banks agree.
        skip = _account_skip(acct, acct_disp, period, year)
        if skip:
            if skip == "manual":
                _record_download_attempt(bank["name"], _acct_key(acct),
                                         f"{year}-{month:02d}", "manual")
            continue

        print(f"\n  → {entity}  ({acct_disp})")

        try:
            _sw_dismiss_open_modal(page)
            # ── Reset to clean statements page ────────────────────────
            # After a download the URL becomes #false (overlay state).
            # Navigate back so dropdowns and Search button are accessible.
            if not _sw_on_statements_page(page.url, sw_stmts_url):
                page.goto(sw_stmts_url)
                page.wait_for_load_state("networkidle")
                time.sleep(1)
                if "/statements" not in page.url:
                    # The portal bounced us (stale path, expired overlay state):
                    # re-enter through the nav rather than scraping the wrong page.
                    print(f"     ↩ Landed on {page.url} — re-opening Statements via the nav")
                    _sw_navigate_to_statements_page(page)
                    sw_stmts_url = _sw_statements_url(page.url, bank["login_url"])

            # ── Set the three dropdowns ────────────────────────────────
            if not _sw_set_statement_type(page, stmt_type):
                print("     ⚠ Statement type may not be set — continuing.")

            _sw_set_period(page, _SW_PERIOD)

            if not _sw_set_account(page, last4):
                raise RuntimeError(f"Account *{last4} not found in dropdown")

            time.sleep(0.3)

            # ── Search ─────────────────────────────────────────────────
            if not _sw_click_search(page):
                raise RuntimeError("Search button not found")
            print(f"     Searching for {period} {year} …")

            # ── Download ───────────────────────────────────────────────
            # _sw_download_statement_for_month prints "✓ Saved" itself
            dest = _sw_download_statement_for_month(page, STAGING_DIR, month, year)
            if dest:
                downloaded.append(dest)
                _record_download_attempt(bank["name"], _acct_key(acct),
                                         f"{year}-{month:02d}", "success")
            else:
                raise RuntimeError(f"Statement for {period} {year} not downloaded")

        except Exception as exc:
            print(f"     ✗  Auto-download failed: {exc}")
            _capture_failure(page, f"sunwest-{last4}-{year}-{month:02d}")
            _record_download_attempt(bank["name"], _acct_key(acct),
                                     f"{year}-{month:02d}", "failed", str(exc))
            pause(
                f"Please manually download the {period} {year} statement for\n"
                f"     {entity} ({acct_disp}) to:\n"
                f"     {STAGING_DIR}"
            )

    return downloaded

# ═══════════════════════════════════════════════════════════════════════════════
# F&M BANK — MYRIAD SYSTEMS (API via htmlhandler.ashx + DownloadHandler.ashx)
#
# Confirmed endpoints (2026-05-04, from browser DevTools XHR):
#   Account list  POST htmlhandler.ashx
#                      Method=GetDocumentList&DocumentGroupingId=1&SubType={st}&IsCSR=0
#                      → JSON [{selected, text, isNew, value:{documentId, numPages}}]
#   PDF download  GET  DownloadHandler.ashx
#                      ?docid={documentId}&mobile=true&cid=FMCC&userid={userId}
#                      → application/pdf bytes
#
# No DOM/mouse interaction needed after login — pure HTTP API calls.
# ═══════════════════════════════════════════════════════════════════════════════

FM_HANDLER_URL  = "https://www.myriadsystems.com/eStatements/htmlhandler.ashx"
FM_DOWNLOAD_URL = "https://www.myriadsystems.com/eStatements/DownloadHandler.ashx"
FM_VIEWER_URL   = "https://www.myriadsystems.com/eStatements/StatementViewer.aspx"

def _fm_load_credentials() -> dict | None:
    """Decrypt F&M Myriad credentials from fm-myriad-creds.json (Fernet/PBKDF2)."""
    if not FM_MYRIAD_CREDS_PATH:
        return None
    try:
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes
    except ImportError:
        print("  ⚠ cryptography not installed — run: pip install cryptography")
        return None

    with open(FM_MYRIAD_CREDS_PATH, encoding="utf-8") as f:
        payload = json.load(f)

    salt   = base64.b64decode(payload["salt"])
    token  = payload["token"].encode()
    master = _master_password("FM_MYRIAD_MASTER_PWD", "F&M Myriad")
    if master is None:
        return None

    try:
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000
        )
        key = base64.urlsafe_b64encode(kdf.derive(master.encode()))
        return json.loads(Fernet(key).decrypt(token).decode())
    except Exception:
        print("  ✗ Wrong master password or corrupted fm-myriad-creds.json.")
        print("    Re-run: python scripts\\encrypt-myriad-creds.py")
        return None

def _browser_was_closed(exc: Exception) -> bool:
    """True when a Playwright call failed because the window/context is gone.

    A manual-login wait blocks for SW_MANUAL_TIMEOUT so a human can complete
    MFA. If they close the window instead — entirely reasonable for a bank they
    have not configured — Playwright raises a generic Error, not PWTimeout, so
    it escaped the `except PWTimeout` and surfaced as an unhandled traceback.
    Run #1033 ended HIGH-risk on "Target page, context or browser has been
    closed" after it had already filed six statements.
    """
    return "has been closed" in str(exc) or "Target closed" in str(exc)


def _fm_login(page, creds: dict | None, month: int, year: int) -> bool:
    """
    Log into Myriad Systems eStatement portal (login.aspx?cid=FMCC).
    Returns True once StatementViewer.aspx is detected.

    ``month``/``year`` are only used to key the bank-level ``failed`` row this
    writes on a login failure — a login happens before any account is known, so
    the row is bank-level (``account_id="*"``).
    """
    page.goto(FM_MYRIAD_LOGIN_URL)
    page.wait_for_load_state("networkidle")

    if creds:
        print("  Auto-login: filling credentials …")
        filled = try_fill(page,
            ['#txtUserID', '#txtUserName', '[name="txtUserID"]',
             '[name="txtUserName"]', 'input[type="text"]:visible'],
            creds["username"])
        try_fill(page,
            ['#txtPassword', '[name="txtPassword"]', 'input[type="password"]:visible'],
            creds["password"])
        if filled:
            try_click(page, [
                ("css", '#btnLogin'),
                ("css", '#btnSubmit'),
                ("css", 'input[value="Login"]'),
                ("css", 'input[type="submit"]'),
                ("css", 'button[type="submit"]'),
                ("text", "Login"),
                ("text", "Sign In"),
            ])
            print("  ✓ Credentials submitted.")

        print(f"  Waiting for login (up to {SW_LOGIN_TIMEOUT // 1000}s) …")
        try:
            page.wait_for_url(lambda url: "StatementViewer" in url,
                              timeout=SW_LOGIN_TIMEOUT)
            print("  ✓ Login successful.")
            return True
        except PWTimeout:
            print("  ✗ Auto-login timed out — switching to manual mode.")

    # Manual fallback
    if _skip_manual_login("F&M Bank"):
        _record_login_failure(CONFIG["banks"]["bank_2"]["name"], month, year, "unattended: manual login required")
        return False
    print(f"  Browser: {FM_MYRIAD_LOGIN_URL}")
    print()
    print("  ─" * 50)
    print("  ACTION REQUIRED: Log into F&M Myriad eStatements portal.")
    print("    Enter your username and password, then click Login.")
    print("  ─" * 50)
    print(f"  Waiting up to {SW_MANUAL_TIMEOUT // 1000}s …", flush=True)
    try:
        page.wait_for_url(lambda url: "StatementViewer" in url,
                          timeout=SW_MANUAL_TIMEOUT)
        print("  ✓ Login detected.")
        return True
    except PWTimeout:
        print("  ✗ Login timed out — aborting F&M Bank.")
        _record_login_failure(CONFIG["banks"]["bank_2"]["name"], month, year, "login timed out")
        return False
    except Exception as exc:
        if not _browser_was_closed(exc):
            raise
        print("  ⊘ Browser window closed — skipping F&M Bank.")
        _record_login_failure(CONFIG["banks"]["bank_2"]["name"], month, year, "browser closed")
        return False

def _fm_get_session(page) -> dict:
    """
    Extract session cookies and userId from the Playwright page after login.
    Returns {'cookies': {name: value, ...}, 'userid': '700188'}.
    """
    all_cookies = page.context.cookies()
    cookies = {c["name"]: c["value"] for c in all_cookies
               if "myriadsystems" in c.get("domain", "").lower()}

    # Extract userId from page JS globals or HTML
    userid = page.evaluate("""
    () => {
        // The viewer page embeds `var hfUserId = "700241";` (measured
        // 2026-10-21) — that is the id its own DownloadHandler links carry.
        for (const g of ['hfUserId','userId','userID','UserId','userid','currentUserId','UserID']) {
            const v = window[g];
            if (v && (typeof v === 'number' || typeof v === 'string'))
                return String(v).replace(/\\D/g, '').slice(0, 10) || null;
        }
        // Scan page HTML for userid= pattern (appears in DownloadHandler URL stubs)
        const html = document.documentElement.innerHTML;
        const m = html.match(/hfUserId\\s*=\\s*["'](\\d{4,8})/i)
               || html.match(/userid[=&]["']?(\\d{4,8})/i)
               || html.match(/user[_-]?id[=:]["']?(\\d{4,8})/i);
        return m ? m[1] : null;
    }
    """)
    if userid:
        print(f"  userId: {userid}")
    else:
        print("  ⚠ userId not found in page — will intercept first download request")
    return {"cookies": cookies, "userid": userid or ""}

def _fm_api_post(cookies: dict, payload: dict) -> object:
    """POST to htmlhandler.ashx with session cookies. Returns parsed JSON or None."""
    import urllib.request
    import urllib.parse
    import gzip as _gz
    body = urllib.parse.urlencode(payload).encode()
    headers = {
        "Content-Type":     "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "Accept":           "*/*",
        "Accept-Encoding":  "gzip, deflate",
        "Referer":          FM_VIEWER_URL,
        "Cookie":           "; ".join(f"{k}={v}" for k, v in cookies.items()),
    }
    req = urllib.request.Request(
        FM_HANDLER_URL, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            try:
                raw = _gz.decompress(raw)
            except Exception:
                pass
            return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        print(f"     API POST error: {exc}")
        return None

def _fm_pick_subtype(acct: dict, dropdown_subtypes: dict) -> tuple[str, str]:
    """``(subtype, source)`` for an F&M account.

    The portal's #AccountList is the authority: Myriad re-issues SubType ids
    (measured 2026-10-21: config said 800435/800526…, the portal served
    800650/800684…), and a stale id returns "0 statements available" for
    every month with no error. So the value discovered from the live dropdown
    wins; ``myriad_subtype`` in bank-config.json is the fallback for when
    discovery found no entry for the account, and a mismatch is printed so the
    config can be refreshed. Raises when neither source has an id.
    """
    last4 = str(acct.get("acct", ""))[-4:]
    discovered = str(dropdown_subtypes.get(last4, "") or "")
    configured = str(acct.get("myriad_subtype", "") or "")
    if configured == "FILL_IN":
        configured = ""
    if discovered:
        if configured and configured != discovered:
            print(f"     ⚠ myriad_subtype in bank-config.json is stale for {acct.get('acct')}: "
                  f"{configured} → portal now serves {discovered}; using the portal's")
        return discovered, "dropdown"
    if configured:
        return configured, "config"
    raise RuntimeError(
        f"myriad_subtype not found for {acct.get('acct')}.\n"
        f"     Config has no value and dropdown match by last-4 ({last4}) failed.\n"
        f"     Open the Myriad portal → DevTools → Network → XHR → click account\n"
        f"     → read SubType from GetDocumentList POST payload → add to bank-config.json."
    )


def _fm_pick_userid(cfg_userid: str, page_userid: str) -> tuple[str, str]:
    """The userId the viewer page embeds (``var hfUserId = "…"``) wins over
    ``myriad_userid`` in bank-config.json.

    Measured 2026-10-21: config carried 700188, the page served 700241, and
    the config value was overriding the page's — so every
    ``DownloadHandler.ashx`` GET for every account and month answered a
    non-PDF (63 "PDF download failed" rows in one run), a day after the
    SubType ids had been re-issued the same way (PR #202). The portal re-keys
    these ids; the config is a fallback for a page that does not expose one,
    not the authority.

    Returns ``(userid, source)`` with source in ``page`` / ``config`` / ``none``.
    """
    cfg = str(cfg_userid or "").strip()
    if cfg in ("CHANGE_ME", "FILL_IN"):
        cfg = ""
    page = str(page_userid or "").strip()
    if page:
        if cfg and cfg != page:
            print(f"  ⚠ myriad_userid in bank-config.json is stale: {cfg} → "
                  f"portal now serves {page}; using the portal's")
        return page, "page"
    if cfg:
        return cfg, "config"
    return "", "none"


def _fm_find_subtypes(page) -> dict:
    """
    Read the #AccountList <select> element after login.
    Each option value is JSON: {"DocumentGroupingId":1,"SubType":800435}
    Returns a dict: {"last4_of_account": "subtype_str", ...}

    Codegen-confirmed (2026-05-03): Playwright select_option uses the JSON value
    directly, e.g. select_option('{"DocumentGroupingId":1,"SubType":800435}')
    """
    try:
        page.wait_for_selector("#AccountList", timeout=10_000)
    except Exception:
        print("  ⚠ #AccountList not found — cannot auto-discover SubTypes")
        return {}

    options = page.evaluate("""
    () => {
        const sel = document.querySelector("#AccountList");
        if (!sel) return [];
        return Array.from(sel.options).map(o => ({
            text:  o.text.trim(),
            value: o.value.trim()
        })).filter(o => o.value !== '');
    }
    """)

    mapping = {}   # last4 → subtype_str
    all_opts = []  # for logging
    for opt in options:
        try:
            val = json.loads(opt["value"])
            subtype = str(val.get("SubType", ""))
            if not subtype:
                continue
            text = opt["text"]
            all_opts.append((subtype, text))
            # Extract last 4 digits from option text as the match key
            m = re.search(r'(\d{4})\D*$', text)
            if m:
                mapping[m.group(1)] = subtype
        except Exception:
            continue

    if all_opts:
        print(f"  #AccountList options ({len(all_opts)}):")
        for st, txt in all_opts:
            print(f"    SubType={st} → {txt}")
    return mapping

def _fm_discover_subtype_via_request(page, acct_num: str) -> str | None:
    """
    Click the account row and intercept the GetDocumentList XHR to extract SubType.
    Used as fallback when DOM scan doesn't surface the SubType.
    """
    from urllib.parse import parse_qsl
    needle   = f"[#{acct_num}]"
    captured = []

    def _on_req(request):
        if "htmlhandler.ashx" in request.url and request.method == "POST":
            body = request.post_data or ""
            if "GetDocumentList" in body:
                params = dict(parse_qsl(body))
                st = params.get("SubType")
                if st:
                    captured.append(st)

    page.on("request", _on_req)
    try:
        info = page.evaluate("""
        (needle) => {
            const els = Array.from(document.querySelectorAll('*'))
                .filter(el => (el.innerText||'').includes(needle)
                           && el.children.length === 0);
            if (!els.length) return null;
            const el = els[0];
            el.scrollIntoView({behavior:'instant', block:'nearest'});
            const r = el.getBoundingClientRect();
            return {x: r.x+r.width/2, y: r.y+r.height/2, w: r.width, h: r.height};
        }
        """, needle)

        if info and info["w"] > 0 and info["h"] > 0:
            page.mouse.click(info["x"], info["y"])
        else:
            try:
                page.get_by_text(needle, exact=False).first.click(timeout=5_000)
            except Exception:
                pass

        # Wait up to 4 s for the XHR
        for _ in range(40):
            if captured:
                break
            time.sleep(0.1)
        time.sleep(0.5)
    finally:
        page.remove_listener("request", _on_req)

    return captured[0] if captured else None

def _fm_discover_userid_via_request(page) -> str | None:
    """
    Capture userId by intercepting the first DownloadHandler.ashx request
    that fires when the browser automatically previews a document.
    """
    from urllib.parse import parse_qs, urlparse
    captured = []

    def _on_req(request):
        if "DownloadHandler.ashx" in request.url:
            parsed = urlparse(request.url)
            params = parse_qs(parsed.query)
            uid = params.get("userid", [None])[0]
            if uid:
                captured.append(uid)

    page.on("request", _on_req)
    try:
        time.sleep(3.0)   # wait for any auto-preview request
    finally:
        page.remove_listener("request", _on_req)

    return captured[0] if captured else None

def _fm_get_document_list(cookies: dict, subtype: str) -> list:
    """
    POST GetDocumentList for one account.
    Returns list of {text, documentId, numPages}.
    """
    result = _fm_api_post(cookies, {
        "Method":             "GetDocumentList",
        "DocumentGroupingId": "1",
        "SubType":            subtype,
        "IsCSR":              "0",
    })
    if not isinstance(result, list):
        return []
    out = []
    for item in result:
        doc_id = (item.get("value") or {}).get("documentId")
        if doc_id:
            out.append({
                "text":       item.get("text", ""),
                "documentId": doc_id,
                "numPages":   (item.get("value") or {}).get("numPages", 1),
            })
    return out

def _fm_find_doc_for_month(doc_list: list, month: int, year: int) -> int | None:
    """Return documentId for the target month, or None if not found."""
    import calendar
    last    = calendar.monthrange(year, month)[1]
    targets = [f"{month:02d}/{d:02d}/{year}" for d in range(last, last - 5, -1)]
    for doc in doc_list:
        if any(t in doc["text"] for t in targets):
            return doc["documentId"]
    return None

def _fm_download_pdf(session: dict, document_id: int,
                     staging: Path, stem: str) -> Path | None:
    """
    GET DownloadHandler.ashx?docid={id}&mobile=true&cid=FMCC&userid={userId}
    Saves the PDF to staging and returns its Path, or None on failure.
    """
    import urllib.request
    import urllib.parse
    import gzip as _gz
    cookies = session["cookies"]
    userid  = session["userid"]

    headers = {
        "Accept":          "application/pdf,*/*",
        "Accept-Encoding": "gzip, deflate",
        "Referer":         FM_VIEWER_URL,
        "Cookie":          "; ".join(f"{k}={v}" for k, v in cookies.items()),
    }
    # The viewer's own JS (DesktopInit.02052026.js) uses two forms: the
    # "DocPageSave" mobile link with cid+userid, and the plain desktop click
    # `DownloadHandler.ashx?docid=<id>` on the session cookie alone. Try the
    # first, fall back to the second — a wrong userid answers a non-PDF.
    candidates = []
    if userid:
        candidates.append(("mobile", urllib.parse.urlencode({
            "docid": document_id, "mobile": "true", "cid": "FMCC", "userid": userid})))
    candidates.append(("desktop", urllib.parse.urlencode({"docid": document_id})))

    for form, params in candidates:
        url = f"{FM_DOWNLOAD_URL}?{params}"
        shown = f"docid={document_id}" + (f"&…userid={userid}" if form == "mobile" else "")
        print(f"     GET {FM_DOWNLOAD_URL}?{shown}  [{form} form]")
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers), timeout=30
            ) as resp:
                raw = resp.read()
        except Exception as exc:
            print(f"     ✗ Download error ({form} form): {exc}")
            continue
        try:
            raw = _gz.decompress(raw)
        except Exception:
            pass
        if raw[:4] != b"%PDF":
            print(f"     ✗ Response not a PDF ({form} form; first 60 bytes: {raw[:60]!r})")
            continue
        dest = staging / stem
        i = 2
        while dest.exists():
            p = Path(stem)
            dest = staging / f"{p.stem}_{i}{p.suffix}"
            i += 1
        dest.write_bytes(raw)
        print(f"     ✓  Saved: {dest.name}")
        return dest
    return None

def download_fmbank(page, accounts: list, month: int, year: int,
                    dry_run: bool, first_run: bool = True) -> list:
    """
    Download F&M Bank statements via Myriad API.

    Confirmed flow (2026-05-04):
      1. Login with Playwright (auto fills credentials, waits for StatementViewer)
      2. Extract session cookies + userId from browser
      3. For each account: discover SubType, POST GetDocumentList, GET PDF
         No DOM/mouse interaction needed after login.
    """
    period = month_name(month, year)
    print(f"\n{'='*60}")
    print(f"  F&M Bank (Myriad eStatements) — {period} {year}")
    print(f"{'='*60}")

    if first_run:
        creds = _fm_load_credentials()
        print(f"  Mode: {'automated login (encrypted credentials)' if creds else 'manual login'}")
        print()
        if not _fm_login(page, creds, month, year):
            return []

    if dry_run:
        print("  [DRY RUN] Skipping downloads.")
        return []

    # Extract session cookies from the logged-in browser
    session = _fm_get_session(page)
    print(f"  Cookies: {list(session['cookies'].keys())}")

    # The viewer page's own userId wins over bank-config.json — the portal
    # re-issues it, and a stale one makes every PDF GET answer a non-PDF.
    session["userid"], uid_source = _fm_pick_userid(
        CONFIG["banks"]["bank_2"].get("myriad_userid", ""), session["userid"])
    if uid_source == "page":
        print(f"  userId (from viewer page): {session['userid']}")
    elif uid_source == "config":
        print(f"  userId (from config; page did not expose one): {session['userid']}")
    else:
        print("  ⚠ userId not found on the page and myriad_userid not set in "
              "bank-config.json — the desktop download form will be tried without it")

    # Read all SubTypes from the #AccountList dropdown (codegen-confirmed, reliable).
    # Used as automatic fallback for any account whose myriad_subtype is still FILL_IN.
    print("  Reading #AccountList dropdown for SubTypes …")
    dropdown_subtypes = _fm_find_subtypes(page)  # {last4: subtype_str}

    downloaded = []
    for acct in accounts:
        entity   = acct["entity"]
        acct_num = acct["acct"]

        # disabled / skip_auto: one shared helper, so all four banks agree.
        skip = _account_skip(acct, acct_num, period, year)
        if skip:
            if skip == "manual":
                _record_download_attempt(CONFIG["banks"]["bank_2"]["name"],
                                         _acct_key(acct), f"{year}-{month:02d}",
                                         "manual")
            continue

        print(f"\n  → {entity}  ({acct_num})")

        try:
            # The live #AccountList dropdown wins over bank-config.json — the
            # portal re-issues SubType ids and a stale one lists 0 statements.
            subtype, source = _fm_pick_subtype(acct, dropdown_subtypes)
            if source == "dropdown":
                print(f"     SubType (from portal dropdown): {subtype}")
            else:
                print(f"     SubType (from config; not in dropdown): {subtype}")
            print(f"     SubType: {subtype}")

            # Get document list
            doc_list = _fm_get_document_list(session["cookies"], subtype)
            print(f"     {len(doc_list)} statements available")
            for d in doc_list[:4]:
                print(f"       {d['text']} → id={d['documentId']}")

            # Find target month
            document_id = _fm_find_doc_for_month(doc_list, month, year)
            if not document_id:
                avail = [d["text"] for d in doc_list[:4]]
                raise RuntimeError(
                    f"No {period} {year} statement. Available: {avail}")
            print(f"     documentId={document_id} for {period} {year}")

            # Download PDF
            stem = f"FM_{acct_num}_{month:02d}_{year}.pdf"
            dest = _fm_download_pdf(session, document_id, STAGING_DIR, stem)
            if dest:
                downloaded.append(dest)
                _record_download_attempt(CONFIG["banks"]["bank_2"]["name"],
                                         _acct_key(acct), f"{year}-{month:02d}",
                                         "success")
            else:
                raise RuntimeError("PDF download failed — see errors above")

        except Exception as exc:
            print(f"     ✗  Auto-download failed: {exc}")
            # F&M is an HTTP API after login, but SubType discovery reads the DOM
            # — so the page is still the evidence when discovery is what broke.
            _capture_failure(page, f"fmbank-{acct_num}-{year}-{month:02d}")
            _record_download_attempt(CONFIG["banks"]["bank_2"]["name"], _acct_key(acct),
                                     f"{year}-{month:02d}", "failed", str(exc))
            pause(
                f"Please manually download the {period} {year} statement for\n"
                f"     {entity} ({acct_num}) to:\n"
                f"     {STAGING_DIR}",
                "Press Enter when ready …"
            )

    return downloaded

# ═══════════════════════════════════════════════════════════════════════════════
# BLUEVINE — Playwright
# Encrypted credentials auto-fill email + password; user handles MFA only.
# ═══════════════════════════════════════════════════════════════════════════════

def _bluevine_load_credentials() -> dict | None:
    """Decrypt Bluevine credentials from bluevine-creds.json (Fernet/PBKDF2)."""
    if not BLUEVINE_CREDS_PATH:
        return None
    try:
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes
    except ImportError:
        print("  ⚠ cryptography not installed — run: pip install cryptography")
        return None

    with open(BLUEVINE_CREDS_PATH, encoding="utf-8") as f:
        payload = json.load(f)

    salt   = base64.b64decode(payload["salt"])
    token  = payload["token"].encode()
    master = _master_password("BLUEVINE_MASTER_PWD", "Bluevine")
    if master is None:
        return None

    try:
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000
        )
        key = base64.urlsafe_b64encode(kdf.derive(master.encode()))
        return json.loads(Fernet(key).decrypt(token).decode())
    except Exception:
        print("  ✗ Wrong master password or corrupted bluevine-creds.json.")
        print("    Re-run: python scripts\\encrypt-bluevine-creds.py")
        return None

_BV_NAV_DEADLINE_S = 45.0   # tests shrink this; a cold SPA load can take >30 s


def _bv_click_first_visible(page, candidates: list, deadline_s: float | None = None) -> str:
    """Poll EVERY candidate until one is visible, click it, return its label.

    ``candidates`` is ``[(label, lambda: locator), …]``. The 2026-10-21 nav
    tried them one after another with a 6 s wait each: after the cold
    ``/dashboard/documents/`` route load the SPA re-bootstraps its feature
    flags, the Banking Statements card appeared later than the candidate
    that would have matched it, and the remaining 30 s went to shapes that
    never exist on this page. The probe showed the card at 0.0 s after a
    sidebar click and well within a minute after a route load — so the right
    locator must keep being re-checked for the whole deadline.

    A candidate that is merely not there yet is polled; one whose lookup
    RAISES (closed page, a fake that forbids locators) aborts at once with
    that error.
    """
    limit = time.time() + (deadline_s if deadline_s is not None else _BV_NAV_DEADLINE_S)
    while True:
        for label, make in candidates:
            loc = make().first
            if loc.count() and loc.is_visible():
                loc.click()
                return label
        if time.time() >= limit:
            raise RuntimeError(
                f"none of {[c[0] for c in candidates]} became visible within "
                f"{deadline_s if deadline_s is not None else _BV_NAV_DEADLINE_S:.0f}s")
        page.wait_for_timeout(500)


def _bv_goto_statements(page, login_url: str) -> str:
    """Sidebar → Documents → Banking Statements. Returns the hop that FAILED
    if it raises (``documents`` / ``statements``) via the exception's note, or
    ``"statements"`` on success.

    Measured 2026-10-21 (capture bluevine-nav-statements on /dashboard/home):
    the sidebar item is now ``<a href="/dashboard/documents/">`` with the
    label text ``Documents`` (``data-qa="documents label"``); the 2026-05
    codegen link ``Documents & Reports`` no longer exists, so the nav timed
    out on every run since and a human clicked through by hand. The legacy
    name is kept as the first candidate in case the bank A/B-tests the
    sidebar; the route itself is the last resort.
    """
    if "statement" in (page.url or "").lower():
        return "statements"

    from urllib.parse import urlsplit
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(login_url))

    try:
        # Probe 2026-10-21: the sidebar entry is <a href="/dashboard/documents/">;
        # a client-side click keeps the app booted, so it goes first.
        _bv_click_first_visible(page, [
            ("a[href='/dashboard/documents/']", lambda: page.locator('a[href="/dashboard/documents/"]')),
            ("[data-qa='documents label']", lambda: page.locator('[data-qa="documents label"]')),
            ("link 'Documents'",           lambda: page.get_by_role("link", name="Documents", exact=True)),
            ("link 'Documents & Reports'", lambda: page.get_by_role("link", name="Documents & Reports")),
        ], deadline_s=min(15.0, _BV_NAV_DEADLINE_S))
    except Exception as first_exc:
        # The sidebar may be collapsed or still rendering; the route is stable.
        try:
            page.goto(f"{origin}/dashboard/documents/")
        except Exception as exc:
            raise RuntimeError(f"documents hop: {first_exc}; goto fallback: {exc}") from exc
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except Exception:
        pass   # the poll below is the real wait

    try:
        _bv_click_first_visible(page, [
            ("[data-test-id='statements.bank']", lambda: page.locator('[data-test-id="statements.bank"]')),
            ("text 'Banking Statements'",     lambda: page.get_by_text("Banking Statements")),
            ("text 'Bank Statements'",        lambda: page.get_by_text("Bank Statements")),
            ("link ~Statements",              lambda: page.get_by_role("link", name=re.compile("Statements", re.I))),
        ])
    except Exception as exc:
        raise _BvNavError("statements", str(exc)) from exc
    return "statements"


_BV_YEAR_RE = re.compile(r"^\s*(19|20)\d{2}\s*$")


def _bv_year_slot(page):
    """The Vuetify v-select whose selection text is a bare 4-digit year.

    Probe 2026-10-21 on /dashboard/statements: two ``div[role=button]
    [aria-haspopup=listbox]`` slots — Account ("Account\nBluevine Checking
    (...8170)") and Year ("2026"). The 2026-05 codegen's role=button
    lookup by the name "Year" matched nothing on this build.
    """
    return page.locator('div[role="button"][aria-haspopup="listbox"]').filter(has_text=_BV_YEAR_RE)


def _bv_select_year(page, year: int) -> str:
    """Make the statements table show ``year``. Returns ``already`` / ``selected``.

    Opening the slot renders ``div[role=listbox]`` with one ``role=option``
    per year (2023…2026 measured); the table re-renders after a pick, so the
    function waits for a month link of the chosen year before returning.
    """
    slot = _bv_year_slot(page).first
    slot.wait_for(state="visible", timeout=15_000)
    if (slot.inner_text() or "").strip() == str(year):
        return "already"
    slot.click()
    opt = page.get_by_role("option", name=str(year), exact=True).first
    opt.wait_for(state="visible", timeout=8_000)
    opt.click()
    _bv_month_links(page).filter(has_text=str(year)).first.wait_for(state="visible", timeout=15_000)
    return "selected"


def _bv_month_links(page):
    """Every statement-download link in the table (``span.h-link`` whose
    ``data-qa`` contains ``statement-download``; text like "September 2026")."""
    return page.locator('[data-qa*="statement-download"]')


def _bv_month_link(page, month_word: str, year: int):
    """The download link for one month, by its full "<Month> <Year>" text; a
    bare-month text match is the fallback for a build without the data-qa."""
    exact = _bv_month_links(page).filter(
        has_text=re.compile(rf"^\s*{month_word}\s+{year}\s*$"))
    if exact.count():
        return exact.first
    return page.get_by_text(month_word).first


class _BvNavError(RuntimeError):
    """Carries which hop failed so the capture label can name the page."""

    def __init__(self, hop: str, msg: str):
        super().__init__(msg)
        self.hop = hop


def download_bluevine(page, accounts: list, month: int, year: int,
                      dry_run: bool, first_run: bool = True) -> list:
    """
    Download Bluevine statements via Playwright.

    Confirmed flow from codegen (2026-05-03), nav re-derived 2026-10-21:
      1. Fill email + password → Sign in
      2. MFA: click Send → enter code → check Trust this device → Confirm
      3. Sidebar "Documents" (href /dashboard/documents/) → Banking Statements
         (``_bv_goto_statements``; the 2026-05 link was "Documents & Reports")
      4. Year v-select → role=option "<year>" (``_bv_select_year``), then the
         "<Month> <Year>" statement-download link → download fires
    """
    period     = month_name(month, year)
    month_word = date(year, month, 1).strftime("%B")   # "April"
    bank       = CONFIG["banks"]["bank_3"]
    print(f"\n{'='*60}")
    print(f"  Bluevine — {period} {year}")
    print(f"{'='*60}")

    if first_run:
        # ── Login ─────────────────────────────────────────────────────────────
        page.goto(bank["login_url"])
        page.wait_for_load_state("networkidle")
        time.sleep(1)

        creds = _bluevine_load_credentials()
        auto  = creds is not None
        print(f"  Mode: {'automated login (encrypted credentials)' if auto else 'manual login'}")

        # Email (codegen: get_by_role("textbox", name="Email"))
        try:
            page.get_by_role("textbox", name="Email").fill(
                creds["email"] if auto else bank["username"]
            )
            print(f"  Email pre-filled: {(creds['email'] if auto else bank['username'])}")
        except Exception:
            print("  ⚠ Email field not found")

        if auto:
            # Fill password
            try:
                page.get_by_role("textbox", name="Password").fill(creds["password"])
            except Exception:
                try:
                    page.locator('input[type="password"]').first.fill(creds["password"])
                except Exception:
                    print("  ⚠ Password field not found — fill manually")
            # Click Sign In
            try:
                page.get_by_role("button", name="Sign in").click(timeout=5_000)
                print("  ✓ Credentials submitted — waiting for MFA prompt …")
            except Exception:
                print("  ⚠ Sign in button not found — click manually")

        if _skip_manual_login("Bluevine"):
            _record_login_failure(bank["name"], month, year, "unattended: manual login required")
            return []
        print("\n  ⏸  Bluevine — complete MFA in the browser window if prompted:")
        print("       1. Click Send (to receive OTP)")
        print('       2. Enter the verification code')
        print('       3. Check "Trust this device" (skips MFA on future runs)')
        print("       4. Click Confirm — wait until the main dashboard is visible.")
        print(f"  Waiting up to {SW_MANUAL_TIMEOUT // 1000}s for dashboard …", flush=True)
        try:
            page.wait_for_url(
                lambda url: "login" not in url.lower(),
                timeout=SW_MANUAL_TIMEOUT,
            )
            print("  ✓ Dashboard detected.")
        except PWTimeout:
            print("  ✗ Bluevine login timed out — aborting.")
            _record_login_failure(bank["name"], month, year, "login timed out")
            return []
        except Exception as exc:
            if not _browser_was_closed(exc):
                raise
            print("  ⊘ Browser window closed — skipping Bluevine.")
            _record_login_failure(bank["name"], month, year, "browser closed")
            return []

    if dry_run:
        print("  [DRY RUN] Skipping downloads.")
        return []

    # ── Navigate to Banking Statements ────────────────────────────────────────
    # Sidebar "Documents" → Banking Statements. The hop that fails names
    # itself in the capture label (bluevine-nav-documents / -statements) so
    # the next re-derivation starts from the right page.
    hop = "documents"
    try:
        hop = _bv_goto_statements(page, bank["login_url"])
        time.sleep(1)
        print(f"  Statements page: {page.url}")
    except Exception as e:
        hop = getattr(e, "hop", "documents")
        _capture_failure(page, f"bluevine-nav-{hop}")
        _record_download_attempt(bank["name"], "*", f"{year}-{month:02d}",
                                 "failed", f"nav ({hop}): {e}")
        pause(
            f"Could not auto-navigate to Banking Statements ({e}).\n"
            "     Please click: Documents -> Banking Statements",
            "Press Enter when the statements list is visible …"
        )

    # ── Select year ───────────────────────────────────────────────────────────
    # Confirmed from codegen: Year button → year text
    if _manual_step(bank, "year"):
        # OPEN_WORK item 7: the selector is broken until re-derived. A present
        # human does the step — this is a configured hand-off, not a failure.
        pause(
            f"Select {year} in the statements list by hand "
            f"(manual step: year — OPEN_WORK item 7).",
            f"Press Enter when {year} is selected …"
        )
    else:
        try:
            how = _bv_select_year(page, year)
            print(f"  Year {year}: {'already shown' if how == 'already' else 'selected'}")
        except Exception as e:
            print(f"  ⚠ Year selection failed ({e}) — ensure {year} is visible")
            _capture_failure(page, f"bluevine-year-{year}")
            pause(f"Select {year} in the statements list by hand.",
                  f"Press Enter when {year} is selected …")

    # ── Download per account ──────────────────────────────────────────────────
    downloaded = []
    for acct in accounts:
        entity   = acct["entity"]
        acct_num = acct.get("acct_last4") or acct.get("acct", "")

        # disabled / skip_auto: one shared helper, so all four banks agree.
        skip = _account_skip(acct, f"x{acct_num}", period, year)
        if skip:
            if skip == "manual":
                _record_download_attempt(bank["name"], _acct_key(acct),
                                         f"{year}-{month:02d}", "manual")
            continue

        print(f"\n  → {entity}  (x{acct_num})")

        try:
            # Clicking the "<Month> <Year>" link triggers the download.
            with page.expect_download(timeout=15_000) as dl_info:
                _bv_month_link(page, month_word, year).click(timeout=8_000)
            dl   = dl_info.value
            dest = STAGING_DIR / dl.suggested_filename
            dl.save_as(str(dest))
            print(f"     ✓  Saved: {dest.name}")
            downloaded.append(dest)
            _record_download_attempt(bank["name"], _acct_key(acct),
                                     f"{year}-{month:02d}", "success")

        except Exception as exc:
            print(f"     ✗  Auto-download failed: {exc}")
            _capture_failure(page, f"bluevine-{acct_num}-{year}-{month:02d}")
            _record_download_attempt(bank["name"], _acct_key(acct),
                                     f"{year}-{month:02d}", "failed", str(exc))
            pause(
                f"Please manually download the {period} {year} statement for\n"
                f"     {entity} (x{acct_num}) to:\n"
                f"     {STAGING_DIR}",
                "Press Enter when ready …"
            )

    return downloaded

# ═══════════════════════════════════════════════════════════════════════════════
# NBKC — Playwright
# Re-derived 2026-10-21 from an attended probe (scratchpad logs/nbkc-probe):
#   www.nbkc.com #user_id / #password → Log In → MFA (user) → Q2 dashboard
#   (secure.nbkc.com/…#/dashboard) → sidebar "Statements & Docs" → the
#   documents app is an IFRAME (extensions-prd.nbkc.com/view-documents):
#   div.doc-groups > div.year-group > button.year-group-header ("2026 · 9
#   statements", q2-icon chevron-up/down) + div.doc-list > q2-item.doc-row
#   ("September — Statement", q2-btn.view-button). "View" opens the Q2
#   over-panel (#q2AppOverpanel) whose #overpanelIFrame src is the PDF itself
#   (…/q2/api/statements/view?session=…); fetching that URL through the
#   browser context returns %PDF. The 2026-05 flow (Account dropdown → Period
#   dropdown → "Download document") no longer exists on this build.
# ═══════════════════════════════════════════════════════════════════════════════

def _nbkc_load_credentials() -> dict | None:
    """Decrypt NBKC credentials from nbkc-creds.json (Fernet/PBKDF2)."""
    if not NBKC_CREDS_PATH:
        return None
    try:
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes
    except ImportError:
        print("  ⚠ cryptography not installed — run: pip install cryptography")
        return None

    with open(NBKC_CREDS_PATH, encoding="utf-8") as f:
        payload = json.load(f)

    salt   = base64.b64decode(payload["salt"])
    token  = payload["token"].encode()
    master = _master_password("NBKC_MASTER_PWD", "NBKC")
    if master is None:
        return None

    try:
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000
        )
        key = base64.urlsafe_b64encode(kdf.derive(master.encode()))
        return json.loads(Fernet(key).decrypt(token).decode())
    except Exception:
        print("  ✗ Wrong master password or corrupted nbkc-creds.json.")
        print("    Re-run: python scripts\\encrypt-nbkc-creds.py")
        return None

_NBKC_NAV_DEADLINE_S = 120.0    # the Q2 dashboard can take a long while to render
_NBKC_ROWS_DEADLINE_S = 45.0    # per attempt; the app is reloaded once when it stays blank
_NBKC_DOC_FRAME_MARK = "view-documents"
_NBKC_ROW = "q2-item.doc-row"


def _nbkc_doc_frame(page):
    """The documents app iframe (extensions-prd.nbkc.com/view-documents), or None."""
    for fr in page.frames:
        if _NBKC_DOC_FRAME_MARK in (fr.url or ""):
            return fr
    return None


def _nbkc_rows_visible(frame) -> bool:
    try:
        rows = frame.locator(_NBKC_ROW)
        return bool(rows.count()) and rows.first.is_visible()
    except Exception:
        return False


def _nbkc_wait_doc_rows(page, deadline_s: float | None = None, reloads: int = 1):
    """Wait for the documents iframe to show statement rows; return the frame.

    Measured 2026-10-21: the Q2 extension sometimes renders BLANK after the
    Statements & Docs click and stays so until the page is refreshed (a
    browser reload re-mounts the app on the same hash route). So after a
    rows-deadline with nothing rendered the page is reloaded, once.
    """
    per_try = deadline_s if deadline_s is not None else _NBKC_ROWS_DEADLINE_S
    attempt = 0
    while True:
        limit = time.time() + per_try
        while time.time() < limit:
            fr = _nbkc_doc_frame(page)
            if fr is not None and _nbkc_rows_visible(fr):
                return fr
            page.wait_for_timeout(500)
        if attempt >= reloads:
            raise RuntimeError(
                f"documents iframe showed no statement rows within {per_try:.0f}s"
                + (f" (after {attempt} reload)" if attempt else ""))
        attempt += 1
        print(f"  ⚠ Documents app blank after {per_try:.0f}s — reloading the page (attempt {attempt}) …")
        page.reload()
        try:
            page.wait_for_load_state("domcontentloaded", timeout=30_000)
        except Exception:
            pass


def _nbkc_goto_statements(page):
    """Sidebar "Statements & Docs" (polled) → documents iframe with rows."""
    link = page.get_by_role("link", name="Statements & Docs")
    limit = time.time() + _NBKC_NAV_DEADLINE_S
    while True:
        if link.count() and link.first.is_visible():
            break
        if time.time() >= limit:
            raise RuntimeError(f"'Statements & Docs' link not visible within {_NBKC_NAV_DEADLINE_S:.0f}s")
        page.wait_for_timeout(500)
    link.first.click()
    return _nbkc_wait_doc_rows(page)


def _nbkc_select_account(frame, acct_num: str) -> str:
    """Pick ``acct_num`` in the q2-select "Account" when it is not already
    selected. Returns ``already`` / ``selected`` / ``absent``.

    One account today (q2-option value="5553229", aria-selected="true"); the
    picker is honoured so a second account does not silently download the
    first one's statements.
    """
    opt = frame.locator(f'q2-option[value="{acct_num}"]')
    if not opt.count():
        return "absent"
    if (opt.first.get_attribute("aria-selected") or "").lower() == "true":
        return "already"
    frame.locator("q2-select").first.click()
    opt.first.wait_for(state="visible", timeout=8_000)
    opt.first.click()
    frame.page.wait_for_timeout(1000)
    return "selected"


def _nbkc_year_group(frame, year: int):
    """``div.year-group`` whose header names ``year``; expands it if collapsed."""
    group = frame.locator("div.year-group").filter(
        has=frame.locator("span.year-group-year", has_text=re.compile(rf"^\s*{year}\s*$")))
    if not group.count():
        raise RuntimeError(f"no statement group for {year} on the documents page")
    group = group.first
    rows = group.locator(_NBKC_ROW)
    if not rows.count() or not rows.first.is_visible():
        group.locator("button.year-group-header").first.click()
        rows.first.wait_for(state="visible", timeout=10_000)
    return group


def _nbkc_fetch_statement(page, frame, month_word: str, year: int, dest: Path) -> Path:
    """Click View on "<Month> — Statement" inside the year group, fetch the
    over-panel iframe's PDF through the browser context, close the panel.

    The over-panel renders the PDF in Chromium's own viewer, whose download
    button Playwright cannot reach — but the iframe src IS the PDF
    (…/q2/api/statements/view?session=…), and a context request carrying the
    session returns it (probe 2026-10-21: 3/3 rows, %PDF, right periods).
    """
    group = _nbkc_year_group(frame, year)
    row = group.locator(_NBKC_ROW).filter(
        has_text=re.compile(rf"{month_word}\s*[—–-]\s*Statement"))
    if not row.count():
        raise RuntimeError(f"no '{month_word} — Statement' row under {year}")
    view = row.first.locator("q2-btn.view-button")
    (view.first if view.count() else row.first).click()

    panel = page.locator("#overpanelIFrame")
    src = ""
    limit = time.time() + 30
    while time.time() < limit:
        if panel.count():
            src = panel.first.get_attribute("src") or ""
            if "statements/view" in src:
                break
        page.wait_for_timeout(300)
    if "statements/view" not in src:
        raise RuntimeError("statement viewer panel did not open")
    print(f"     GET {src.split('?')[0]}?session=…")
    resp = page.context.request.get(src)
    body = resp.body()
    _nbkc_close_panel(page)
    if resp.status != 200 or body[:4] != b"%PDF":
        raise RuntimeError(
            f"viewer URL answered {resp.status} "
            f"{resp.headers.get('content-type', '')} (first bytes {body[:20]!r})")
    i = 2
    final = dest
    while final.exists():
        final = dest.with_name(f"{dest.stem}_{i}{dest.suffix}")
        i += 1
    final.write_bytes(body)
    return final


def _nbkc_close_panel(page) -> None:
    """Close the over-panel so the next row is clickable (best effort)."""
    try:
        btn = page.locator('q2-btn[test-id="btnClose"]')
        if btn.count():
            btn.first.click(timeout=5_000)
            page.locator("#overpanelIFrame").first.wait_for(state="hidden", timeout=5_000)
    except Exception:
        pass


def download_nbkc(page, accounts: list, month: int, year: int,
                  dry_run: bool, first_run: bool = True) -> list:
    """
    Download NBKC statements via Playwright.

    Flow (re-derived 2026-10-21, see the section header above):
      1. Fill #user_id + #password → Log In
      2. MFA: click "Text Message" → enter Secure Access Code → Submit
         → click "Register Device" (skips MFA on repeat runs in same profile)
      3. "Statements & Docs" (polled; the Q2 dashboard renders slowly) →
         documents iframe rows (reloaded once if the app renders blank)
      4. Per month: expand the year group if collapsed, click View on the
         "<Month> — Statement" row, fetch the over-panel iframe's PDF URL
         through the browser context, close the panel.
    """
    period     = month_name(month, year)
    month_word = date(year, month, 1).strftime("%B")   # "April"
    bank       = CONFIG["banks"]["bank_4"]
    print(f"\n{'='*60}")
    print(f"  NBKC — {period} {year}")
    print(f"{'='*60}")

    if first_run:
        # ── Login ─────────────────────────────────────────────────────────────
        page.goto(bank["login_url"])
        try:
            page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass  # nbkc.com redirects during load; goto() already waited for "load"
        time.sleep(1)

        creds = _nbkc_load_credentials()
        auto  = creds is not None
        print(f"  Mode: {'automated login (encrypted credentials)' if auto else 'manual login'}")

        # www.nbkc.com login form (probe 2026-10-21): #user_id, #password,
        # button[type=submit] "Log In". The role lookups are the fallback.
        login_id = creds["login_id"] if auto else bank["username"]
        if not try_fill(page, ['#user_id', '[name="user_id"]'], login_id):
            try:
                page.get_by_role("textbox", name="Login ID").fill(login_id)
            except Exception:
                print("  ⚠ Login ID field not found")
        else:
            print(f"  Login ID pre-filled: {login_id}")

        if auto:
            if not try_fill(page, ['#password', 'input[type="password"]'], creds["password"]):
                print("  ⚠ Password field not found — fill manually")
            try:
                page.get_by_role("button", name="Log In").click(timeout=5_000)
                print("  ✓ Credentials submitted — waiting for MFA prompt …")
            except Exception:
                print("  ⚠ Log In button not found — click manually")

        if _skip_manual_login("NBKC"):
            _record_login_failure(bank["name"], month, year, "unattended: manual login required")
            return []
        print("\n  ⏸  NBKC — complete MFA in the browser window if prompted:")
        print('       1. Click "Text Message" to receive OTP')
        print("       2. Enter the Secure Access Code → Submit")
        print('       3. Click "Register Device" (skips MFA on future runs)')
        print("       Wait until the main account dashboard is visible.")
        print(f"  Waiting up to {SW_MANUAL_TIMEOUT // 1000}s for dashboard …", flush=True)
        try:
            page.wait_for_url(
                lambda url: "nbkc.com" in url and "login" not in url.lower(),
                timeout=SW_MANUAL_TIMEOUT,
            )
            print("  ✓ Dashboard detected.")
        except PWTimeout:
            print("  ✗ NBKC login timed out — aborting.")
            _record_login_failure(bank["name"], month, year, "login timed out")
            return []
        except Exception as exc:
            if not _browser_was_closed(exc):
                raise
            print("  ⊘ Browser window closed — skipping NBKC.")
            _record_login_failure(bank["name"], month, year, "browser closed")
            return []

    if dry_run:
        print("  [DRY RUN] Skipping downloads.")
        return []

    # ── Navigate to Statements & Docs ─────────────────────────────────────────
    frame = None
    if _manual_step(bank, "nav"):
        # A configured hand-off, not a failure: a present human does the step.
        pause(
            "Open Statements & Docs by hand (manual step: nav).",
            "Press Enter when the statements page is visible …"
        )
        try:
            frame = _nbkc_wait_doc_rows(page)
        except Exception as e:
            print(f"  ⚠ Documents list not found after the manual step ({e}).")
    else:
        try:
            frame = _nbkc_goto_statements(page)
            print(f"  Statements page: {page.url.split('?')[0]}  (documents iframe ready)")
        except Exception as e:
            print(f"  ⚠ Could not auto-navigate to Statements & Docs ({e}).")
            _capture_failure(page, "nbkc-nav-statements")
            _record_download_attempt(bank["name"], "*", f"{year}-{month:02d}",
                                     "failed", f"nav: {e}")
            pause("Open Statements & Docs by hand and wait for the statement list.",
                  "Press Enter when the statements list is visible …")
            try:
                frame = _nbkc_wait_doc_rows(page, deadline_s=20)
            except Exception as e2:
                print(f"  ⚠ Documents list still not found ({e2}).")

    # ── Download per account ──────────────────────────────────────────────────
    downloaded = []
    for acct in accounts:
        entity   = acct["entity"]
        acct_num = acct.get("acct", "")

        # disabled / skip_auto: one shared helper, so all four banks agree.
        skip = _account_skip(acct, acct_num, period, year)
        if skip:
            if skip == "manual":
                _record_download_attempt(bank["name"], _acct_key(acct),
                                         f"{year}-{month:02d}", "manual")
            continue

        print(f"\n  → {entity}  ({acct_num})")

        try:
            if frame is None:
                raise RuntimeError("documents iframe not available")
            _nbkc_select_account(frame, acct_num)
            dest = _nbkc_fetch_statement(page, frame, month_word, year,
                                         STAGING_DIR / f"NBKC_{acct_num}_{month:02d}_{year}.pdf")
            print(f"     ✓  Saved: {dest.name}")
            downloaded.append(dest)
            _record_download_attempt(bank["name"], _acct_key(acct),
                                     f"{year}-{month:02d}", "success")

        except Exception as exc:
            print(f"     ✗  Auto-download failed: {exc}")
            _capture_failure(page, f"nbkc-{acct_num}-{year}-{month:02d}")
            _record_download_attempt(bank["name"], _acct_key(acct),
                                     f"{year}-{month:02d}", "failed", str(exc))
            pause(
                f"Please manually download the {period} {year} statement for\n"
                f"     {entity} ({acct_num}) to:\n"
                f"     {STAGING_DIR}",
                "Press Enter when ready …"
            )

    return downloaded

# =============================================================================
# STAGING LIFECYCLE
# =============================================================================

_PREVIOUS_DIRNAME = "_previous"
_LOCK_NAME = ".download.lock"
_LOCK_STALE_SECONDS = 6 * 3600   # matches reap_orphaned_runs (CLAUDE.md)

def _prepare_staging(staging: Path, dry_run: bool) -> None:
    """Clear last run's PDFs out of staging without ever destroying one.

    A dry run must not touch an existing statement, and a real run must not
    unlink one either: a manually downloaded or unfiled statement that landed in
    staging before this run would otherwise be gone. Moving them under
    ``_previous/<timestamp>/`` takes them out of ``rename-statements.py``'s
    non-recursive ``staging/*.pdf`` glob exactly as deletion did, but keeps the
    file. ``_previous/`` is not pruned by this script (nor by
    ``rename-statements.py``) — housekeeping there is an operator concern.
    """
    staging.mkdir(parents=True, exist_ok=True)
    old_files = sorted(staging.glob("*.pdf"))
    if not old_files:
        return
    if dry_run:
        print(f"  Staging: {len(old_files)} existing PDF(s) left in place (dry run)")
        return
    dest = staging / _PREVIOUS_DIRNAME / datetime.now().strftime("%Y%m%d-%H%M%S")
    dest.mkdir(parents=True, exist_ok=True)
    for f in old_files:
        f.rename(dest / f.name)
    print(f"  Moved {len(old_files)} old file(s) to {dest}")

def _acquire_lock(staging: Path) -> Path:
    """Take ``staging/.download.lock``; refuse an overlapping run.

    Two runs sharing staging delete and rename each other's files. The lock is a
    plain ``O_CREAT | O_EXCL`` file containing the pid and start time. A lock
    younger than six hours means another run is live (or crashed recently) and
    this run refuses; an older one is stale and is replaced. ``--dry-run`` takes
    the lock too — a dry run still opens portals.
    """
    staging.mkdir(parents=True, exist_ok=True)
    lock = staging / _LOCK_NAME
    if lock.exists():
        age = time.time() - lock.stat().st_mtime
        if age < _LOCK_STALE_SECONDS:
            try:
                holder = lock.read_text(encoding="utf-8").strip() or "unknown"
            except OSError:
                holder = "unknown"
            print(f"  ✗ Another download run holds {lock} ({holder}) — refusing to start.")
            raise SystemExit(1)
        print(f"  Stale lock {lock} ({age / 3600:.1f}h old) — replacing it.")
        try:
            lock.unlink()
        except FileNotFoundError:
            pass
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f"pid={os.getpid()} started={datetime.now().isoformat(timespec='seconds')}\n")
    return lock

def _release_lock(lock: Path | None) -> None:
    """Best-effort removal — a failure here must not mask the run's result.

    ``None`` means this run never took a lock (``_acquire_lock`` refused an
    overlap, or failed): releasing must not touch the other run's file.
    """
    if lock is None:
        return
    try:
        lock.unlink()
    except FileNotFoundError:
        pass

# =============================================================================
# ORCHESTRATOR
# =============================================================================

_db_conn_loaded = False

_LOGIN_FAILURES: dict[str, str] = {}

def _record_login_failure(bank_name: str, month: int, year: int, error_msg: str) -> None:
    """Bank-level ``failed`` row for a month whose login never happened.

    Login runs once per bank per run (``first_run``), so the three login-shaped
    causes — unattended skip, login timed out, browser closed — can only be
    seen from the first month's call. The row is written for that month here
    and the cause is remembered so ``main()`` (``_carry_login_failure``) writes
    the same row for every other month in a multi-month run: without that, a
    backfill ``--start-date 01-2026 --end-date 04-2026`` whose login failed
    carried one bank-level row for January and nothing bank-level for the rest.
    """
    _record_download_attempt(bank_name, "*", f"{year}-{month:02d}", "failed", error_msg)
    _LOGIN_FAILURES[bank_name] = error_msg


def _carry_login_failure(bank_name: str, months: list) -> None:
    """After the first month: copy a remembered login failure to the remaining
    months of the run. One-shot — the entry is consumed. Writes nothing when
    the first month logged in (or recorded nothing)."""
    msg = _LOGIN_FAILURES.pop(bank_name, None)
    if not msg:
        return
    for m, y in months[1:]:
        _record_download_attempt(bank_name, "*", f"{y}-{m:02d}", "failed", msg)


def _acct_key(acct: dict) -> str:
    """The identifier every ``bank_download_attempts`` row uses for an account.

    Success rows used to be keyed on the downloaded filename (``path.stem``),
    so a success and a failure for the same account never shared a key. This is
    the one key both now use — the account's last-4 — for all four banks, whose
    account dicts carry ``acct_last4`` (SunWest, Bluevine) or ``acct`` (F&M,
    NBKC).
    """
    last4 = acct.get("acct_last4") or str(acct.get("acct", ""))[-4:]
    return f"*{last4}" if last4 else "?"

# Every ``failed`` outcome of this run, in order. The exit code reads this list,
# not the database: the DB write below is best-effort and must never decide
# whether a run "succeeded".
_FAILED_ATTEMPTS: list[tuple[str, str, str, str]] = []

EXIT_FAILED_ATTEMPTS = 3
EXIT_NOTE = ("Exit codes: 0 = every attempted statement was handled, 3 = ran but at "
             "least one download attempt FAILED (a statement may be missing — review "
             "the failed attempts above), 1 = crashed.")


def _exit_code() -> int:
    """3 when any download attempt failed; 0 otherwise."""
    return EXIT_FAILED_ATTEMPTS if _FAILED_ATTEMPTS else 0


def _record_download_attempt(bank_name: str, account_id: str, month_str: str,
                              outcome: str, error_msg: str = None) -> None:
    """Best-effort: log one download outcome to bank_download_attempts.

    A ``failed`` outcome is also remembered in-process (``_FAILED_ATTEMPTS``)
    whether or not the database write works.

    The connection is a ``with`` block: it used to be closed only on the
    success path, so each failed INSERT leaked a pooled connection and five
    failures exhausted the pool.
    """
    if outcome == "failed":
        _FAILED_ATTEMPTS.append((bank_name, account_id, month_str, str(error_msg or "")))
    try:
        from db.connection import get_connection
        with get_connection("office_manager") as conn:
            conn.execute(
                "INSERT INTO bank_download_attempts "
                "(bank_name, account_id, month, outcome, error_msg) "
                "VALUES (?, ?, ?, ?, ?)",
                (bank_name, account_id, month_str, outcome, error_msg),
            )
    except Exception:
        pass

def main():
    default_month, default_year = prev_month()
    default_start = f"{default_month:02d}-{default_year}"

    # -- Company config -----------------------------------------------------------
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
    from core.config_loader import get_config
    _company     = get_config("company-profile")
    COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))

    parser = argparse.ArgumentParser(
        description=f"Download {COMPANY_NAME} bank statements to staging."
    )
    parser.add_argument("--bank", choices=["bank_1", "bank_2", "bank_3", "bank_4"],
                        help="Run a single bank (default: all)")
    parser.add_argument("--start-date", metavar="MM-YYYY", default=default_start,
                        help=f"First statement month to download (default: {default_start})")
    parser.add_argument("--end-date",   metavar="MM-YYYY", default=None,
                        help="Last statement month to download (default: same as --start-date)")
    parser.add_argument("--account", metavar="LAST4",
                        help="Filter to a single account by last-4 digits")
    parser.add_argument("--dry-run", action="store_true",
                        help="Open login pages but skip all downloads")
    args = parser.parse_args()

    try:
        months = parse_month_range(args.start_date, args.end_date)
    except ValueError as e:
        print(f"Error: {e}")
        raise SystemExit(1)

    lock_path: Path | None = None

    banks_to_run = (
        {args.bank: CONFIG["banks"][args.bank]}
        if args.bank
        else CONFIG["banks"]
    )

    date_range = (f"{months[0][0]:02d}-{months[0][1]}"
                  if len(months) == 1
                  else f"{months[0][0]:02d}-{months[0][1]} -> {months[-1][0]:02d}-{months[-1][1]}")

    print(f"\n{'=' * 60}")
    print(f"  {COMPANY_NAME} -- Bank Statement Downloader")
    print(f"  Period  : {date_range}  ({len(months)} month{'s' if len(months) != 1 else ''})")
    print(f"  Banks   : {', '.join(b['name'] for b in banks_to_run.values())}")
    print(f"  Staging : {STAGING_DIR}")
    if args.dry_run:
        print("  Mode    : DRY RUN")
    print(f"  Run     : {'UNATTENDED — manual-login waits are skipped' if _unattended() else 'attended'}")
    print(f"{'=' * 60}\n")

    all_downloaded = []
    manual_only_skipped = []

    try:
        # Take the lock before touching staging, INSIDE the try: a failure in
        # the cleanup (or anything else before the browser block) must still
        # release it. A dry run takes the lock too — a dry run opens portals.
        lock_path = _acquire_lock(STAGING_DIR)
        _prepare_staging(STAGING_DIR, args.dry_run)
        with sync_playwright() as pw:
            for bank_key, bank_cfg in banks_to_run.items():
                accounts = bank_cfg["accounts_to_download"]
                # Filter by --account last-4 if specified
                if args.account:
                    accounts = [a for a in accounts
                                if (a.get("acct_last4") or a.get("acct", "")[-4:]) == args.account]
                    if not accounts:
                        print(f"  ⚠ No accounts matching *{args.account} for {bank_cfg['name']}")
                        continue

                # A bank whose portal needs a human is skipped when no human is
                # there, and attempted when one is — never reported as a failure.
                manual_reason = _manual_only_reason(bank_cfg)
                if manual_reason:
                    if _unattended():
                        print(f"\n  ⊘ {bank_cfg['name']}: manual-only — {manual_reason}")
                        print("    Skipped by config on an unattended run. This is not a failure.")
                        manual_only_skipped.append((bank_cfg["name"], manual_reason))
                        for m, y in months:
                            _record_download_attempt(bank_cfg["name"], "*", f"{y}-{m:02d}",
                                                     "manual_only", manual_reason)
                        continue
                    print(f"\n  ℹ  {bank_cfg['name']} is flagged manual-only — {manual_reason}")
                    print("     Attempting anyway: a human is present to finish it by hand.")

                if bank_key == "bank_1":
                    print(f"\n{'-' * 60}")
                    print(f"  SunWest Bank — {len(months)} month(s) to download")
                    # Persistent profile: SunWest's emailed code is a DEVICE
                    # check, and a fresh browser is a new device every run.
                    ctx, page, close_browser = bank_otp.launch_bank_context(
                        pw, "sunwest", headless=False, args=["--start-maximized"],
                        accept_downloads=True, no_viewport=True)
                    bank_otp.hide_sunwest_bulletins(page)
                    try:
                        for i, (m, y) in enumerate(months):
                            cur_month = (m, y)
                            dl = download_sunwest(page, accounts, m, y, args.dry_run,
                                                  first_run=(i == 0))
                            all_downloaded.extend(dl)
                            if i == 0:
                                _carry_login_failure(bank_cfg["name"], months)
                    except Exception as exc:
                        print(f"\n  X  Unexpected error in SunWest: {exc}")
                        import traceback; traceback.print_exc()
                        _record_download_attempt(bank_cfg["name"], "*",
                                                 f"{cur_month[1]}-{cur_month[0]:02d}",
                                                 "failed", f"unexpected: {exc}")
                    finally:
                        close_browser()

                elif bank_key == "bank_2":
                    print(f"\n{'-' * 60}")
                    print(f"  F&M Bank — {len(months)} month(s) to download")
                    browser = pw.chromium.launch(headless=False, args=["--start-maximized"])
                    ctx  = browser.new_context(accept_downloads=True, no_viewport=True)
                    page = ctx.new_page()
                    try:
                        for i, (m, y) in enumerate(months):
                            cur_month = (m, y)
                            dl = download_fmbank(page, accounts, m, y, args.dry_run,
                                                 first_run=(i == 0))
                            all_downloaded.extend(dl)
                            if i == 0:
                                _carry_login_failure(bank_cfg["name"], months)
                    except Exception as exc:
                        print(f"\n  X  Unexpected error in F&M Bank: {exc}")
                        import traceback; traceback.print_exc()
                        _record_download_attempt(bank_cfg["name"], "*",
                                                 f"{cur_month[1]}-{cur_month[0]:02d}",
                                                 "failed", f"unexpected: {exc}")
                    finally:
                        browser.close()

                elif bank_key == "bank_3":
                    # Bluevine — Playwright with encrypted credentials
                    print(f"\n{'-' * 60}")
                    print(f"  Bluevine — {len(months)} month(s) to download")
                    browser = pw.chromium.launch(headless=False, args=["--start-maximized"])
                    ctx  = browser.new_context(accept_downloads=True, no_viewport=True)
                    page = ctx.new_page()
                    try:
                        for i, (m, y) in enumerate(months):
                            cur_month = (m, y)
                            dl = download_bluevine(page, accounts, m, y, args.dry_run,
                                                   first_run=(i == 0))
                            all_downloaded.extend(dl)
                            if i == 0:
                                _carry_login_failure(bank_cfg["name"], months)
                    except Exception as exc:
                        print(f"\n  X  Unexpected error in Bluevine: {exc}")
                        import traceback; traceback.print_exc()
                        _record_download_attempt(bank_cfg["name"], "*",
                                                 f"{cur_month[1]}-{cur_month[0]:02d}",
                                                 "failed", f"unexpected: {exc}")
                    finally:
                        browser.close()

                else:
                    # NBKC (bank_4) — Playwright with encrypted credentials
                    print(f"\n{'-' * 60}")
                    print(f"  NBKC — {len(months)} month(s) to download")
                    browser = pw.chromium.launch(headless=False, args=["--start-maximized"])
                    ctx  = browser.new_context(accept_downloads=True, no_viewport=True)
                    page = ctx.new_page()
                    try:
                        for i, (m, y) in enumerate(months):
                            cur_month = (m, y)
                            dl = download_nbkc(page, accounts, m, y, args.dry_run,
                                               first_run=(i == 0))
                            all_downloaded.extend(dl)
                            if i == 0:
                                _carry_login_failure(bank_cfg["name"], months)
                    except Exception as exc:
                        print(f"\n  X  Unexpected error in NBKC: {exc}")
                        import traceback; traceback.print_exc()
                        _record_download_attempt(bank_cfg["name"], "*",
                                                 f"{cur_month[1]}-{cur_month[0]:02d}",
                                                 "failed", f"unexpected: {exc}")
                    finally:
                        browser.close()

    finally:
        _release_lock(lock_path)

    # -- Summary ---------------------------------------------------------------
    # The supervisor reviews this text. A configured skip has to read as a
    # decision, not as something that went wrong \u2014 run #1032/#1033 were both
    # reviewed HIGH-risk for work they had actually completed.
    print(f"\n{'=' * 60}")
    print(f"  All done  --  {len(all_downloaded)} file(s) downloaded to {STAGING_DIR}")
    for p in all_downloaded:
        print(f"    \u2713  {p.name}")
    if manual_only_skipped:
        print(f"\n  Manual-only banks skipped by config (expected, not a failure): "
              f"{len(manual_only_skipped)}")
        for name, reason in manual_only_skipped:
            print(f"    \u2298  {name} \u2014 {reason}")
    if _FAILED_ATTEMPTS:
        print(f"\n  Failed attempts: {len(_FAILED_ATTEMPTS)}")
        for bank, acct, month, msg in _FAILED_ATTEMPTS:
            print(f"    \u2717  {bank} {acct} {month}: {msg[:160]}")
        print(f"  {EXIT_NOTE}")
    print(f"{'=' * 60}\n")
    return _exit_code()

if __name__ == "__main__":
    sys.exit(main())
