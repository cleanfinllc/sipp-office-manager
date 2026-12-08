"""
SunWest Bank — Playwright Balance Scraper

Automatically logs into the SunWest portal using encrypted credentials,
then iterates through each account in the dropdown and scrapes the
Available Balance. Matches accounts to the three SunWest LLCs by last-4
account digits stored in bank-config.json.

Credential setup (one-time):
  python scripts/encrypt-sunwest-creds.py

Set master password as env var to avoid being prompted each run:
  $env:SUNWEST_MASTER_PWD = "your-master-password"

If sunwest-creds.json is missing, falls back to manual login.

Page structure (Angular site, confirmed 2026-12-02):
  - Accounts page:     /smallbusiness/app/accounts (the old /accounts redirects home)
  - Account selector:  ng-select, combobox #selectAccount; options are
                       .ng-dropdown-panel .ng-option, rendered only while open
  - Account name:      h2.panel-title  e.g. "MAPELWOOD AVE SOLAR LLC (*3285) DDA"
  - Available Balance: p.active-class  e.g. "$39,526.03"

Called by 1_fetch_balances.py when bank_key == "bank_1".
Standalone test:  python scripts/fetch_sunwest_balances.py

Requirements:
  pip install playwright cryptography
  playwright install chromium
"""

import base64
import getpass
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
from core.config_loader import module_config_path
from core.money import parse_amount
from core import bank_otp

BASE_DIR   = Path(__file__).parent.parent
SCRIPT_DIR = Path(__file__).parent
CREDS_FILE = BASE_DIR.parent.parent / "credentials" / "encrypted" / "sunwest-creds.json"

LOGIN_URL        = "https://sunwest.olbanking.com/smallbusiness/auth"
# The Angular site (seen 2026-12-02) serves accounts under /app/; the old
# /smallbusiness/accounts now redirects to the dashboard.
ACCOUNTS_URL     = "https://sunwest.olbanking.com/smallbusiness/app/accounts"
SELECT_ACCOUNT   = "#selectAccount"            # ng-select combobox ("Select An Account")
NG_OPTION        = ".ng-dropdown-panel .ng-option"  # rendered only while it is open
LOGIN_TIMEOUT    = 60   # seconds to wait for a human to finish (MFA / manual password)
AUTO_LOGIN_TIMEOUT = 12  # seconds the STORED credentials get on their own
MANUAL_TIMEOUT   = 180  # seconds to wait when user logs in manually
DROPDOWN_TIMEOUT = 30   # seconds to wait for the account picker to render
BALANCE_TIMEOUT  = 10   # seconds to wait for balance to render after selecting account

# ── Credential decryption ─────────────────────────────────────────

def load_credentials() -> dict | None:
    """
    Load and decrypt SunWest credentials from sunwest-creds.json.
    Master password is read from env var SUNWEST_MASTER_PWD, or prompted.
    Returns dict with company_id, user_id, password — or None if unavailable.
    """
    if not CREDS_FILE.exists():
        return None

    try:
        from cryptography.fernet import Fernet, InvalidToken  # noqa: F401 — availability probe
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes
    except ImportError:
        print("  ⚠ cryptography not installed — falling back to manual login.")
        print("    Run: pip install cryptography")
        return None

    with open(CREDS_FILE, encoding="utf-8") as f:
        payload = json.load(f)

    salt  = base64.b64decode(payload["salt"])
    token = payload["token"].encode()

    # Get master password: env var → interactive prompt (TTY only)
    master_pwd = os.environ.get("SUNWEST_MASTER_PWD", "").strip()
    if not master_pwd:
        if not sys.stdin.isatty():
            print("  ✗ SUNWEST_MASTER_PWD env var not set and no TTY available.")
            print("    Set SUNWEST_MASTER_PWD in .env.local (Docker) or your shell.")
            return None
        print()
        master_pwd = getpass.getpass("  SunWest master password: ")

    def derive_key(pwd: str) -> bytes:
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=480_000,
        )
        return base64.urlsafe_b64encode(kdf.derive(pwd.encode()))

    try:
        key   = derive_key(master_pwd)
        f     = Fernet(key)
        creds = json.loads(f.decrypt(token).decode())
        return creds
    except Exception:
        print("  ✗ Wrong master password or corrupted credentials file.")
        print("    Re-run: python3 modules/cash-management/scripts/encrypt-sunwest-creds.py")
        return None

# ── Emailed verification code ─────────────────────────────────────

def _otp_mailbox():
    """(mailbox, ids already present) for SunWest's emailed login code.

    The ``otp_email`` block lives with SunWest's other login settings in the
    bank downloader's bank-config.json (``banks.bank_1.otp_email``), so the two
    SunWest logins cannot drift apart. ``(None, None)`` when not configured.
    """
    try:
        path = module_config_path("bank-downloader", "bank-config.json")
        with open(path, encoding="utf-8") as fh:
            bank = (json.load(fh).get("banks") or {}).get("bank_1") or {}
    except (OSError, ValueError):
        bank = {}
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


# ── Auto-login ────────────────────────────────────────────────────

def _sunwest_logged_in(url: str) -> bool:
    """The portal left its /auth pages (login, password, verification)."""
    return "auth" not in url and "login" not in url.lower()


def auto_login(page, creds: dict) -> bool:
    """
    Fill in Company ID, User ID, and Password on the SunWest login page.
    Returns True if login succeeded, False on error.

    CSI olbanking login flow:
      Step 1: Company ID + User ID → click Login
      Step 2: Password → click Login (or Submit)
      MFA: if present, falls back to waiting for user to complete it
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    print("  Auto-login: filling credentials...")

    try:
        # ── Step 1: Company ID + User ID ──────────────────────────
        # Wait for the login form to appear
        page.wait_for_selector('input', state='attached', timeout=15_000)

        # Try common selectors for Company ID and User ID fields
        # CSI olbanking typically uses placeholder text or name attributes
        filled = page.evaluate("""
        (creds) => {
            // Try to find Company ID field
            const companySelectors = [
                'input[name*="company" i]',
                'input[placeholder*="company" i]',
                'input[id*="company" i]',
                'input[autocomplete*="organization" i]',
            ];
            const userSelectors = [
                'input[name*="user" i]',
                'input[placeholder*="user" i]',
                'input[id*="user" i]',
                'input[autocomplete*="username" i]',
            ];

            let companyFilled = false;
            let userFilled    = false;

            for (const sel of companySelectors) {
                const el = document.querySelector(sel);
                if (el && el.offsetParent !== null) {
                    el.focus();
                    el.value = creds.company_id;
                    el.dispatchEvent(new Event('input',  { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    companyFilled = true;
                    break;
                }
            }
            for (const sel of userSelectors) {
                const el = document.querySelector(sel);
                if (el && el.offsetParent !== null) {
                    el.focus();
                    el.value = creds.user_id;
                    el.dispatchEvent(new Event('input',  { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    userFilled = true;
                    break;
                }
            }
            return { companyFilled, userFilled };
        }
        """, {"company_id": creds["company_id"], "user_id": creds["user_id"]})

        if not filled.get("companyFilled") or not filled.get("userFilled"):
            # Fallback: fill by tab order (first input = company, second = user)
            inputs = page.locator('input[type="text"], input:not([type="password"]):not([type="hidden"])')
            count  = inputs.count()
            if count >= 2:
                inputs.nth(0).fill(creds["company_id"])
                inputs.nth(1).fill(creds["user_id"])
            elif count == 1:
                inputs.nth(0).fill(creds["user_id"])

        # Click the first Login/Submit button
        page.evaluate("""
        () => {
            const btns = Array.from(document.querySelectorAll('button, input[type="submit"]'));
            const loginBtn = btns.find(b =>
                /login|sign.?in|next|continue/i.test(b.innerText || b.value || '')
            ) || btns[0];
            if (loginBtn) loginBtn.click();
        }
        """)

        # ── Step 2: Password screen ───────────────────────────────
        # Wait for a password field to appear (second step of login)
        try:
            page.wait_for_selector('input[type="password"]',
                                   state='attached', timeout=10_000)
            page.locator('input[type="password"]').first.fill(bank_otp.sunwest_pin(creds))

            # Click Login/Submit on the password screen
            page.evaluate("""
            () => {
                const btns = Array.from(document.querySelectorAll('button, input[type="submit"]'));
                const loginBtn = btns.find(b =>
                    /login|sign.?in|submit|continue/i.test(b.innerText || b.value || '')
                ) || btns[0];
                if (loginBtn) loginBtn.click();
            }
            """)
            # The click can be silently ignored (2026-12-02); confirm the page moved.
            if not bank_otp.confirm_password_submitted(page, _sunwest_logged_in):
                return False
            print("  ✓ Credentials submitted.")
        except PlaywrightTimeout:
            # Password might have been on the same page — check if we're already logged in
            print("  ⚠ Password screen not detected — checking if already logged in...")

    except Exception as e:
        print(f"  ✗ Auto-login error: {e}")
        return False

    return True

# ── Playwright setup check ────────────────────────────────────────

def check_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401 — availability probe
        return True
    except ImportError:
        print()
        print("  playwright not installed. Run:")
        print("    pip install playwright")
        print("    playwright install chromium")
        sys.exit(1)

# ── Balance parser ────────────────────────────────────────────────

def parse_balance(bal_str: str) -> float | None:
    """Convert '$39,526.03' -> 39526.03, '-$1,234.56' / '(1,234.56)' -> negative.

    Returns None when the text is not an amount ("Loading", "--", ""). It used
    to strip every non-digit, so an overdraft read as a POSITIVE balance, and
    return 0.0 for anything unparseable, which is a real-looking $0.00.
    """
    amount = parse_amount(bal_str)
    return None if amount is None else round(float(amount), 2)

# ── Read one account's balance from the page ──────────────────────

def read_current_balance(page) -> tuple[str, float | None]:
    """
    After selecting an account in the dropdown, read mask and Available Balance.
    Returns (mask, balance); balance is None when it could not be read.
    """
    try:
        page.wait_for_selector('p.active-class', state='attached',
                               timeout=BALANCE_TIMEOUT * 1000)
    except Exception:
        return "", None

    result = page.evaluate("""
    () => {
        const titleEl = document.querySelector('h2.panel-title');
        const titleText = titleEl ? titleEl.innerText : '';
        const maskMatch = titleText.match(/\\(\\*(\\d{4})\\)/);
        const mask = maskMatch ? maskMatch[1] : '';

        const balEl = document.querySelector('p.active-class');
        const balText = balEl ? balEl.innerText.trim() : '';

        return { mask, balance: balText, title: titleText };
    }
    """)

    mask    = result.get("mask", "")
    bal_str = result.get("balance", "0")
    balance = parse_balance(bal_str)
    title   = result.get("title", "")

    if mask and balance is None:
        print(f"    ⚠ ••••{mask}: balance text {bal_str!r} is not an amount - not recorded")
    elif mask:
        print(f"    ••••{mask}  ${balance:>12,.2f}  [{title[:60]}]")
    else:
        print(f"    ⚠ Could not parse mask from: {title[:80]}")

    return mask, balance

# ── Scrape all accounts via dropdown ─────────────────────────────

def _open_account_picker(page) -> bool:
    """Open the "Select An Account" ng-select WITHOUT a pointer click.

    On a headless window the site's side menu and its bulletin banner sit over
    the picker (captured 2026-12-02: "bulletin-item ... intercepts pointer
    events"), so a coordinate click lands on them. ng-select opens on a
    mousedown of its container, or on ArrowDown with the combobox focused;
    neither needs the pointer.
    """
    container = page.locator(f"ng-select:has({SELECT_ACCOUNT}) .ng-select-container").first
    for opener in (lambda: container.dispatch_event("mousedown"),
                   lambda: (page.locator(SELECT_ACCOUNT).focus(),
                            page.keyboard.press("ArrowDown"))):
        try:
            opener()
            page.wait_for_selector(NG_OPTION, state="attached", timeout=5_000)
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _account_labels(page) -> list[str]:
    """Every option the account picker offers, e.g. "MAPLEWOOD AVE DG... (*2222)"."""
    if not _open_account_picker(page):
        return []
    labels = [t.strip() for t in page.locator(NG_OPTION).all_inner_texts() if t.strip()]
    page.keyboard.press("Escape")
    return labels


def _choose_account(page, mask: str) -> bool:
    if not _open_account_picker(page):
        return False
    option = page.locator(NG_OPTION).filter(has_text=f"(*{mask})").first
    try:
        option.dispatch_event("click", timeout=5_000)
        return True
    except Exception:  # noqa: BLE001
        page.keyboard.press("Escape")
        return False


def scrape_all_accounts(page) -> list[dict]:
    """
    Reads every account the picker offers, selects each one, waits for its
    title to show that account, and returns a list of {mask, balance, name}.

    A balance is kept only when the title shows the account that was asked
    for: reading whatever the page shows after a failed switch would record
    the previous account's balance under this one.
    """
    labels = _account_labels(page)
    if not labels:
        print("  ⚠ No account options found in the account picker.")
        return []

    print(f"  Found {len(labels)} account(s) in the picker:")
    for label in labels:
        print(f"    {label}")
    print()

    accounts = []
    for label in labels:
        m = re.search(r'\(\*(\d{4})\)', label)
        if not m:
            print(f"    ⚠ No account mask in {label!r} — skipped")
            continue
        expected_mask = m.group(1)

        if not _choose_account(page, expected_mask):
            print(f"    ⚠ ••••{expected_mask}: could not select it in the picker — not recorded")
            continue
        try:
            page.wait_for_function(
                "m => document.querySelector('h2.panel-title')?.innerText?.includes('*' + m)",
                arg=expected_mask, timeout=BALANCE_TIMEOUT * 1000)
        except Exception:  # noqa: BLE001
            print(f"    ⚠ ••••{expected_mask}: the page never showed this account — not recorded")
            continue
        time.sleep(1)      # the balance block re-renders just after the title

        mask, balance = read_current_balance(page)
        if mask != expected_mask:
            print(f"    ⚠ ••••{expected_mask}: page shows ••••{mask or '?'} — not recorded")
            continue
        if balance is not None:
            accounts.append({"name": label, "mask": mask, "balance": balance})

    return accounts

# ── Match accounts to LLCs ────────────────────────────────────────

def match_to_llcs(accounts: list[dict], config: dict, project_cos: list) -> tuple:
    """
    Match scraped accounts to SunWest LLCs by last-4 digits.
    Returns (balances_dict, unmatched_llcs).
    """
    by_mask = {a["mask"]: a["balance"] for a in accounts}

    balances  = {}
    unmatched = []

    for project_co in project_cos:
        llc_cfg  = config["llcs"][project_co]
        ctrl_num = llc_cfg.get("control_account_number", "xxx")
        oper_num = llc_cfg.get("operating_account_number", "")
        escr_num = llc_cfg.get("escrow_account_number", "")

        ctrl_bal = 0.0     # 0.0 only for an LLC that has no control account
        oper_bal = None
        escr_bal = None

        if ctrl_num.lower() != "xxx":
            target = ctrl_num.lstrip("x")
            if target in by_mask:
                ctrl_bal = by_mask[target]
            else:
                # An existing control account we could not read is UNKNOWN. It
                # used to stay at its 0.0 default and be reported as a balance.
                print(f"    ⚠ {project_co}: control account ••••{target} not found on page")
                unmatched.append(project_co)
                continue

        oper_target = oper_num.lstrip("x")
        if oper_target in by_mask:
            oper_bal = by_mask[oper_target]
        else:
            print(f"    ⚠ {project_co}: operating account ••••{oper_target} not found on page")
            unmatched.append(project_co)
            continue

        # Escrow. scrape_all_accounts() already reads EVERY account in the
        # dropdown, so this balance was being scraped and then discarded simply
        # because nothing matched it to a role. For Maplewood that account (x3376)
        # is the lease reserve — the number the reserve manager needs.
        if escr_num and escr_num.lower() != "xxx":
            escr_target = escr_num.lstrip("x")
            if escr_target in by_mask:
                escr_bal = by_mask[escr_target]
            else:
                print(f"    ⚠ {project_co}: escrow account ••••{escr_target} not found on page")

        balances[project_co] = {
            "control_balance":   ctrl_bal,
            "operating_balance": oper_bal,
            "escrow_balance":    escr_bal,
            "source":            "chrome_scrape",
        }
        ctrl_str = f"${ctrl_bal:>12,.2f}" if ctrl_num.lower() != "xxx" else "    N/A (no control acct)"
        print(f"    ✓ {project_co}")
        print(f"        Control {ctrl_str}  |  Operating ${oper_bal:>12,.2f}")
        if escr_bal is not None:
            print(f"        Escrow  ${escr_bal:>12,.2f}")

    return balances, unmatched

# ── Navigate to accounts after login ─────────────────────────────

def navigate_to_accounts(page, PlaywrightTimeout):
    """Navigate to the Accounts page and wait for the balance dropdown."""
    time.sleep(1)

    # Navigate directly to the accounts URL — avoids clicking nav links that
    # are blocked by loading overlays or bulletin modals after login.
    print("  Navigating to accounts page...")
    page.goto(ACCOUNTS_URL, wait_until="domcontentloaded")

    # Dismiss any bulletin/maintenance popup that may appear on the accounts page
    try:
        page.wait_for_selector('#bulletinsId, .bulletin-panel', timeout=3_000)
        # Try Escape key first (works for most modal dialogs)
        page.keyboard.press("Escape")
        time.sleep(0.3)
    except Exception:
        pass  # no bulletin present

    # Wait for blockUI loading overlay to disappear (up to 20s)
    try:
        page.wait_for_selector('.blockUI.blockOverlay, .blockOverlay',
                               state='hidden', timeout=20_000)
    except Exception:
        pass  # overlay may already be gone

    try:
        page.wait_for_url(lambda url: "/accounts" in url, timeout=15_000)
    except Exception:
        pass

    print("  Waiting for the account picker...")
    try:
        page.wait_for_selector(SELECT_ACCOUNT, state='attached',
                               timeout=DROPDOWN_TIMEOUT * 1000)
    except PlaywrightTimeout:
        return False
    return True

# ── Main entry point ──────────────────────────────────────────────

def fetch_sunwest_balances(config: dict, project_cos: list) -> tuple:
    """
    Log into SunWest (automatically if credentials are available, else manually),
    navigate to Accounts, scrape all balances, match to LLCs.
    Returns (balances_dict, errors_list).
    """
    check_playwright()
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

    # Try to load encrypted credentials
    creds = load_credentials()
    automated = creds is not None

    print()
    print("  [SunWest Bank — Chrome automation]")
    if automated:
        print("  Mode: automated login (encrypted credentials)")
    else:
        print("  Mode: manual login (sunwest-creds.json not found)")
    print()

    # Headless when: Cloud Run, Docker (no DISPLAY), or explicit env override
    no_display = not os.environ.get("DISPLAY")
    is_headless = bool(
        os.environ.get("CLOUD_RUN")
        or os.environ.get("K_SERVICE")
        or os.environ.get("CLOUD_PLATFORM")
        or no_display
        or os.environ.get("PLAYWRIGHT_HEADLESS", "").lower() in ("1", "true")
    )
    with sync_playwright() as pw:
        # Same persistent profile as the statement downloader: SunWest's
        # emailed code is a DEVICE check, so a device registered by either
        # script stays registered for both.
        if is_headless:
            context, page, close_browser = bank_otp.launch_bank_context(
                pw, "sunwest", headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
                viewport={"width": 1920, "height": 1080})
        else:
            context, page, close_browser = bank_otp.launch_bank_context(
                pw, "sunwest", headless=False, args=["--start-maximized"],
                no_viewport=True)
        bank_otp.hide_sunwest_bulletins(page)

        page.goto(LOGIN_URL)

        if automated:
            # ── Automated login ───────────────────────────────────
            print("  Opening SunWest portal...")
            otp_box, known_ids = _otp_mailbox()
            submitted_at = datetime.now(timezone.utc)
            auto_login(page, creds)
            otp = bank_otp.complete_email_otp(
                page, otp_box, known_ids=known_ids, since=submitted_at,
                logged_in=_sunwest_logged_in)
            if otp.status == "completed":
                print("  ✓ Emailed verification code entered.")
            elif otp.status not in ("not_required", "no_prompt"):
                print(f"  ⚠  SunWest verification code: {otp.status}"
                      + (f" — {otp.detail}" if otp.detail else ""))

            # Two-stage wait, so a STORED credential that worked is
            # distinguishable from a human rescuing a stale one. Judging success
            # only by "the URL left /auth within 60s" made those identical: a
            # stale password plus someone at the keyboard printed
            # "✓ Login successful", while the same staleness on the unattended
            # monthly run just timed out with no prior warning.
            def _left_auth(url):
                return "auth" not in url and "login" not in url.lower()
            stored_creds_worked = False
            try:
                page.wait_for_url(_left_auth, timeout=AUTO_LOGIN_TIMEOUT * 1000)
                stored_creds_worked = True
                print("  ✓ Login successful (stored credentials accepted).")
            except PlaywrightTimeout:
                print()
                print("  ⚠  STORED CREDENTIALS DID NOT LOG IN "
                      f"within {AUTO_LOGIN_TIMEOUT}s.")
                print("     Either the emailed verification code was not entered, or the")
                print("     saved SunWest password is stale.")
                print("     Re-encrypt it with:")
                print("       python3 modules/cash-management/scripts/encrypt-sunwest-creds.py")
                print()
                print(f"  Waiting up to {LOGIN_TIMEOUT}s for you to finish in the browser...")
                try:
                    page.wait_for_url(_left_auth, timeout=LOGIN_TIMEOUT * 1000)
                    print("  ✓ Login completed manually — the saved password still needs updating.")
                except PlaywrightTimeout:
                    print(f"  ✗ Login did not complete within {LOGIN_TIMEOUT}s.")
                    print("    Re-encrypt credentials: "
                          "python3 modules/cash-management/scripts/encrypt-sunwest-creds.py")
                    close_browser()
                    return {}, [f"{llc}: SunWest auto-login timed out" for llc in project_cos]

        else:
            # ── Manual login fallback ─────────────────────────────
            print(f"  Browser opened: {LOGIN_URL}")
            print()
            print("  ─────────────────────────────────────────────────────────")
            print("  ACTION REQUIRED: Log into SunWest in the browser window.")
            print("  Steps:")
            print("    1. Enter your Company ID and User ID → click Login")
            print("    2. Enter your password → submit")
            print("    3. Enter the verification code SunWest emails you, and tick")
            print("       'remember this device' if offered (this browser profile is kept)")
            print("  ─────────────────────────────────────────────────────────")
            print()
            print(f"  Waiting up to {MANUAL_TIMEOUT}s for login...", flush=True)
            try:
                page.wait_for_url(
                    lambda url: "auth" not in url and "login" not in url.lower(),
                    timeout=MANUAL_TIMEOUT * 1000,
                )
                print("  ✓ Login detected.")
            except PlaywrightTimeout:
                print(f"  ✗ Login not detected within {MANUAL_TIMEOUT}s.")
                close_browser()
                return {}, [f"{llc}: SunWest login timed out" for llc in project_cos]

        # ── Navigate to accounts and scrape ──────────────────────
        ok = navigate_to_accounts(page, PlaywrightTimeout)
        if not ok:
            print("  ⚠ Account picker not found.")
            close_browser()
            return {}, [f"{llc}: SunWest account picker not found" for llc in project_cos]

        print()
        print("  Scraping account balances...")
        print()
        accounts = scrape_all_accounts(page)
        close_browser()

    if not accounts:
        return {}, [f"{llc}: no accounts scraped from SunWest" for llc in project_cos]

    print()
    print(f"  Scraped {len(accounts)} account(s). Matching to LLCs...")
    print()
    balances, unmatched = match_to_llcs(accounts, config, project_cos)

    errors = [f"{llc}: account not found in SunWest scrape" for llc in unmatched]
    return balances, errors

# ── Standalone test ───────────────────────────────────────────────

if __name__ == "__main__":
    config_file = module_config_path("cash-management", "bank-config.json")
    with open(config_file, encoding="utf-8") as f:
        config = json.load(f)

    sunwest_llcs = [
        llc for llc, data in config["llcs"].items()
        if data["bank"] == "bank_1"
    ]

    print(f"SunWest LLCs to match: {sunwest_llcs}")
    balances, errors = fetch_sunwest_balances(config, sunwest_llcs)

    print()
    if errors:
        print(f"Errors: {errors}")
    if balances:
        print("Balances scraped successfully:")
        for llc, b in balances.items():
            print(f"  {llc}: ctrl=${b['control_balance']:,.2f}  oper=${b['operating_balance']:,.2f}")
