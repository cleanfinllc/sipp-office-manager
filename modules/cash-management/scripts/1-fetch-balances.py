"""
Step 1 — Fetch Balances

Two modes:

  Automated (default):
    bank_1  → Chrome scrape via Playwright (for banks not supported by Plaid)
    bank_2+ → Plaid Balance API (fully automated)
    Configure banks in bank-config.json. Set "plaid": false on banks needing Chrome.
    python scripts/1_fetch_balances.py --month 2026-05

  Manual (--manual):
    Opens each bank's login URL in your browser, then prompts you to
    type in the balance you see for each account.
    python scripts/1_fetch_balances.py --month 2026-05 --manual

Saves results to: balances/YYYY-MM_balances.json
"""

import argparse
import json
import logging
import structlog
import os
import sys
from datetime import datetime
from pathlib import Path

logger = structlog.get_logger("cash_mgmt")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR   = Path(__file__).parent.parent
SCRIPT_DIR = Path(__file__).parent

# -- Company config -----------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
from core.config_loader import get_config
_company     = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))

# Local-first: real bank/Plaid config lives under config/local/ (gitignored);
# the tracked copies are CHANGE_ME templates.
from core.config_loader import config_path, module_config_path
from core.browser import open_url
CONFIG_FILE  = module_config_path("cash-management", "bank-config.json")
PLAID_CONFIG = config_path("plaid-config.json")

def load_config() -> dict:
    with open(CONFIG_FILE, encoding="utf-8") as f:
        return json.load(f)

# ══════════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════════

NO_CONTROL_ACCOUNT = "xxx"  # sentinel: LLC has no control account

def has_control_account(last4: str) -> bool:
    return last4.strip().lower() != NO_CONTROL_ACCOUNT

def parse_dollar(prompt: str) -> float:
    while True:
        raw = input(prompt).strip().lstrip("$").replace(",", "")
        try:
            val = float(raw)
            if val < 0:
                print("   Balance should be ≥ 0. Enter 0 if the account is empty.")
                continue
            return round(val, 2)
        except ValueError:
            print("   Invalid — enter a number like 125000.00 or 125,000.00")

# ══════════════════════════════════════════════════════════════════
#  MODE A: MANUAL ENTRY
# ══════════════════════════════════════════════════════════════════

def fetch_balances_manual(config: dict) -> dict:
    """Interactively collect balances for all LLCs across all banks."""

    # Group LLCs by bank
    banks_to_llcs: dict[str, list] = {}
    for project_co, llc_data in config["llcs"].items():
        banks_to_llcs.setdefault(llc_data["bank"], []).append(project_co)

    all_balances = {}

    print()
    print("  ── MANUAL ENTRY MODE ──────────────────────────────────")
    print("  Log into each bank website and type in the balances you see.")
    print()

    for bank_key, llcs in banks_to_llcs.items():
        bank_cfg  = config["banks"][bank_key]
        bank_name = bank_cfg["name"]
        login_url = bank_cfg["login_url"]
        nav_note  = bank_cfg.get("account_nav_note", "")

        print()
        print("=" * 60)
        print(f"  BANK: {bank_name}")
        print("=" * 60)
        print(f"  Login URL: {login_url}")
        if nav_note:
            print(f"  Navigation: {nav_note}")
        print()

        ans = input(f"  Open {bank_name} login in browser? [Y/n]: ").strip().lower()
        if ans != "n":
            open_url(login_url)
            print("  → Browser opened. Log in, then return here.")

        input("  Press ENTER when you can see account balances...")

        for project_co in llcs:
            llc_cfg   = config["llcs"][project_co]
            ctrl_num  = llc_cfg["control_account_number"]
            ctrl_name = llc_cfg["control_account_name"]
            oper_num  = llc_cfg["operating_account_number"]
            oper_name = llc_cfg["operating_account_name"]

            print()
            print(f"  ── {project_co} ──")

            if has_control_account(ctrl_num):
                ctrl_bal = parse_dollar(
                    f"    Control   [{ctrl_name}  •  Acct #{ctrl_num}]  Balance: $"
                )
            else:
                ctrl_bal = 0.0
                print("    Control   [no control account]  →  $0.00")

            oper_bal = parse_dollar(
                f"    Operating [{oper_name}  •  Acct #{oper_num}]  Balance: $"
            )
            all_balances[project_co] = {
                "control_balance":   ctrl_bal,
                "operating_balance": oper_bal,
                "source":            "manual",
            }
            print(f"    ✓ Recorded: Control ${ctrl_bal:,.2f}  |  Operating ${oper_bal:,.2f}")

    return all_balances

# ══════════════════════════════════════════════════════════════════
#  MODE B: AUTOMATED (Plaid for configured banks, Chrome scrape for others)
# ══════════════════════════════════════════════════════════════════

def load_plaid_client_and_cfg():
    """Load PLAID_CONFIG.json and return (plaid_api_client, plaid_cfg dict)."""
    try:
        import plaid
        from plaid.api import plaid_api
    except ImportError:
        print("plaid-python not installed. Run:")
        print("  pip install plaid-python --break-system-packages")
        sys.exit(1)

    if not PLAID_CONFIG.exists():
        print(f"ERROR: {PLAID_CONFIG} not found.")
        print("Run the one-time setup first:  python scripts\\plaid_link_setup.py")
        sys.exit(1)

    with open(PLAID_CONFIG, encoding="utf-8") as f:
        plaid_cfg = json.load(f)

    env_map = {
        "sandbox":    plaid.Environment.Sandbox,
        "production": plaid.Environment.Production,
    }
    env = env_map.get(plaid_cfg.get("environment", "production").lower(),
                      plaid.Environment.Production)

    configuration = plaid.Configuration(
        host=env,
        api_key={
            "clientId": plaid_cfg["client_id"],
            "secret":   plaid_cfg["secret"],
        }
    )
    return plaid_api.PlaidApi(plaid.ApiClient(configuration)), plaid_cfg

def _format_plaid_error(e: Exception) -> str:
    """Extract structured error info from a Plaid API exception."""
    try:
        import plaid
        if isinstance(e, plaid.ApiException):
            body = json.loads(e.body) if hasattr(e, "body") and e.body else {}
            err = body.get("error", {})
            return (
                f"Plaid API Error — "
                f"status={e.status}, "
                f"error_code={err.get('error_code', 'UNKNOWN')}, "
                f"error_type={err.get('error_type', 'UNKNOWN')}, "
                f"message={err.get('error_message', str(e))}, "
                f"display_message={err.get('display_message', '')}"
            )
    except Exception:
        pass
    return f"Plaid error: {e}"

def get_all_balances_for_token(client, access_token: str) -> list:
    """
    Fetch all accounts for a Plaid access token.
    Returns list of dicts: { account_id, name, mask, balance }.
    """
    from plaid.model.accounts_balance_get_request import AccountsBalanceGetRequest
    import plaid

    try:
        resp = client.accounts_balance_get(
            AccountsBalanceGetRequest(access_token=access_token)
        )
    except plaid.ApiException as e:
        # Re-raise with detailed error info
        raise RuntimeError(_format_plaid_error(e)) from e

    results = []
    for acct in resp["accounts"]:
        bal = acct["balances"]["current"]
        if bal is None:
            bal = acct["balances"]["available"]
        results.append({
            "account_id": acct["account_id"],
            "name":       acct["name"],
            "mask":       acct.get("mask", ""),
            "balance":    round(float(bal), 2) if bal is not None else None,
        })
    return results

def match_account(plaid_accounts: list, last4: str, label: str) -> tuple:
    """
    Find a Plaid account whose mask (last-4) matches `last4`.
    Returns (account_id, balance) or raises ValueError if not found.
    """
    target = last4.lstrip("x")
    if not target:
        raise ValueError(f"{label}: account number is empty in bank-config.json")

    matches = [a for a in plaid_accounts if a["mask"] == target]
    if not matches:
        available = ", ".join(f"{a['name']} (…{a['mask']})" for a in plaid_accounts)
        raise ValueError(
            f"{label}: no account with last-4 '{target}'. "
            f"Available: {available}"
        )
    acct = matches[0]
    if acct["balance"] is None:
        raise ValueError(f"{label}: Plaid returned null balance for account …{target}")
    return acct["account_id"], acct["balance"]

def fetch_balances_manual_for_llcs(config: dict, project_cos: list) -> dict:
    """Manual fallback for a specific subset of LLCs (used when Plaid fails)."""
    balances = {}
    print()
    print("  ── MANUAL FALLBACK for failed LLCs ──────────────────────")
    for project_co in project_cos:
        if project_co not in config["llcs"]:
            continue
        llc_cfg  = config["llcs"][project_co]
        ctrl_num = llc_cfg["control_account_number"]
        oper_num = llc_cfg["operating_account_number"]
        print()
        print(f"  ── {project_co} ──")

        if has_control_account(ctrl_num):
            ctrl_bal = parse_dollar(f"    Control   (#{ctrl_num})  Balance: $")
        else:
            ctrl_bal = 0.0
            print("    Control   [no control account]  →  $0.00")

        oper_bal = parse_dollar(f"    Operating (#{oper_num})  Balance: $")
        balances[project_co] = {
            "control_balance":   ctrl_bal,
            "operating_balance": oper_bal,
            "source":            "manual_fallback",
        }
    return balances

def fetch_balances_automated(config: dict, dry_run: bool = False) -> tuple:
    """
    Fetch all balances in automated mode using Playwright (Chrome scrape) or
    Plaid Balance API, depending on the fetch_method configured per bank in
    bank-config.json. Falls back to manual entry for any account that can't be fetched.
    
    Returns (all_balances dict, errors list).
    """
    client, plaid_cfg = load_plaid_client_and_cfg()

    missing_tokens = [k for k, v in plaid_cfg["access_tokens"].items()
                      if not v and k != "bank_1"]
    if missing_tokens:
        logger.warning(f"Plaid tokens not configured for: {', '.join(missing_tokens)}")
        logger.info(f"  To set up: python scripts\\plaid_link_setup.py --bank {missing_tokens[0]}")

    # Group LLCs by bank
    bank_to_llcs: dict[str, list] = {}
    for project_co, llc_data in config["llcs"].items():
        bank_to_llcs.setdefault(llc_data["bank"], []).append(project_co)

    all_balances = {}
    errors = []
    fetch_warnings = []  # Structured warnings to persist for email

    print()
    print("  ── AUTOMATED MODE ─────────────────────────────────────")
    for bk, bcfg in config.get("banks", {}).items():
        bname = bcfg.get("name", bk)
        print(f"    {bk} ({bname}): see config")
    print()

    for bank_key, llcs_in_bank in bank_to_llcs.items():
        bank_name = config["banks"].get(bank_key, {}).get("name", bank_key)

        # ── bank_1 (SunWest) → Chrome scrape ─────────────────────
        if bank_key == "bank_1":
            import importlib.util
            _sw_path = SCRIPT_DIR / "fetch-sunwest-balances.py"
            _sw_spec = importlib.util.spec_from_file_location("fetch_sunwest_balances", _sw_path)
            _sw = importlib.util.module_from_spec(_sw_spec)
            _sw_spec.loader.exec_module(_sw)
            fetch_sunwest_balances = _sw.fetch_sunwest_balances
            sw_balances, sw_errors = fetch_sunwest_balances(config, llcs_in_bank)
            all_balances.update(sw_balances)
            errors.extend(sw_errors)
            continue

        # ── bank_2, bank_3 → Plaid ────────────────────────────────
        print(f"  [{bank_name}]")
        access_token = plaid_cfg["access_tokens"].get(bank_key)

        if not access_token:
            logger.warning(f"  No Plaid token for {bank_key} — balances for {', '.join(llcs_in_bank)} will require manual entry")
            errors.extend([f"{llc}: no Plaid token for {bank_key}" for llc in llcs_in_bank])
            continue

        try:
            plaid_accounts = get_all_balances_for_token(client, access_token)
        except Exception as e:
            err_detail = _format_plaid_error(e) if 'plaid' in str(type(e).__module__) else str(e)
            print(f"    ✗ Plaid API error: {err_detail}")
            errors.extend([f"{llc}: {err_detail}" for llc in llcs_in_bank])
            continue

        for project_co in llcs_in_bank:
            llc_cfg  = config["llcs"][project_co]
            ctrl_num = llc_cfg["control_account_number"]
            oper_num = llc_cfg["operating_account_number"]

            try:
                if has_control_account(ctrl_num):
                    _, ctrl_bal = match_account(plaid_accounts, ctrl_num,
                                                f"{project_co} Control")
                    ctrl_note = f"${ctrl_bal:>12,.2f}"
                else:
                    ctrl_bal  = 0.0
                    ctrl_note = "    N/A (no control acct)"

                _, oper_bal = match_account(plaid_accounts, oper_num,
                                            f"{project_co} Operating")

                all_balances[project_co] = {
                    "control_balance":   ctrl_bal,
                    "operating_balance": oper_bal,
                    "source":            "plaid",
                }
                print(f"    ✓ {project_co}")
                print(f"        Control {ctrl_note}  |  Operating ${oper_bal:>12,.2f}")
            except Exception as e:
                errors.append(f"{project_co}: {e}")
                print(f"    ✗ {project_co} — {e}")

    if errors:
        print()
        print(f"  ⚠ {len(errors)} account(s) could not be fetched automatically:")
        for err in errors:
            print(f"    • {err}")
        is_cloud = bool(os.environ.get("CLOUD_RUN") or os.environ.get("K_SERVICE")
                            or os.environ.get("CLOUD_PLATFORM"))
        if dry_run or is_cloud:
            if is_cloud:
                print("  [CLOUD RUN] No interactive terminal — skipping manual fallback.")
            else:
                print("  [DRY RUN] Skipping manual fallback for failed accounts.")
            ans = "n"
        else:
            ans = input("\n  Enter balances manually for failed accounts? [Y/n]: ").strip().lower()
        if not dry_run and not is_cloud and ans != "n":
            failed_llcs = [e.split(":")[0].strip() for e in errors]
            seen = set()
            unique_failed = [l for l in failed_llcs if not (l in seen or seen.add(l))]
            all_balances.update(fetch_balances_manual_for_llcs(config, unique_failed))

    # Log errors as ERROR level so they appear prominently in logs
    if errors:
        logger.error(f"Balance fetch errors: {len(errors)} account(s) could not be fetched automatically")
        for err in errors:
            logger.error(f"  - {err}")

    return all_balances, errors

# ══════════════════════════════════════════════════════════════════
#  DB PERSISTENCE
# ══════════════════════════════════════════════════════════════════

def _persist_balances_to_db(month: str, config: dict, all_balances: dict, fetched_at: str):
    """Write fetched balances to cash_balances in office_manager_db.

    Two rows per LLC: one for operating, one for control (if it exists).
    ON CONFLICT updates so re-runs overwrite stale values.
    """
    try:
        from db.connection import get_connection
        conn = get_connection("office_manager")
        for project_co, bal in all_balances.items():
            llc_cfg   = config["llcs"].get(project_co, {})
            bank_key  = llc_cfg.get("bank", "")
            bank_name = config["banks"].get(bank_key, {}).get("name", bank_key)
            method    = bal.get("source", "manual")
            ctrl_num  = llc_cfg.get("control_account_number", "xxx")
            oper_num  = llc_cfg.get("operating_account_number", "")
            rows = [(month, project_co, bank_name, oper_num, "operating",
                     bal.get("operating_balance"), method, fetched_at)]
            if has_control_account(ctrl_num):
                rows.append((month, project_co, bank_name, ctrl_num, "control",
                             bal.get("control_balance"), method, fetched_at))
            # Escrow accounts hold lease reserves. cash_balances only ever
            # recorded operating and control, so the reserve account was
            # invisible to every downstream consumer even when it had been
            # scraped successfully.
            escr_num = llc_cfg.get("escrow_account_number", "")
            if escr_num and bal.get("escrow_balance") is not None:
                rows.append((month, project_co, bank_name, escr_num, "escrow",
                             bal.get("escrow_balance"), method, fetched_at))
            for row in rows:
                conn.execute(
                    """INSERT INTO cash_balances
                           (month, project_co, bank_name, account_number,
                            account_type, balance, fetch_method, fetched_at,
                            as_of_date)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (month, project_co, account_number) DO UPDATE SET
                           balance      = EXCLUDED.balance,
                           fetch_method = EXCLUDED.fetch_method,
                           fetched_at   = EXCLUDED.fetched_at,
                           as_of_date   = EXCLUDED.as_of_date""",
                    row + (str(fetched_at)[:10],),
                )
        conn.commit()
        conn.close()
        print(f"  Balances persisted to Cloud SQL ({len(all_balances)} LLC(s))")
    except Exception as e:
        print(f"  ⚠  DB write skipped: {e}")

# ══════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Fetch LLC account balances")
    parser.add_argument("--month", required=True, help="Payment month YYYY-MM")
    parser.add_argument("--manual", action="store_true",
                        help="Manual entry mode: open each bank URL and type balances yourself")
    parser.add_argument("--dry-run", action="store_true",
                        help="Fetch balances and save local JSON, but skip Cloud SQL writes")
    args = parser.parse_args()

    config = load_config()

    # Configure logging to append to the pipeline log file
    # structlog proxies to the standard logging module, so we configure the
    # underlying stdlib logger "cash_mgmt" with file + stdout handlers.
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    _log_file = log_dir / f"{args.month}_cash_management.log"
    _stdlib_logger = logging.getLogger("cash_mgmt")
    if not _stdlib_logger.handlers:
        _fmt = logging.Formatter(
            "%(asctime)s  %(levelname)-8s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )
        _fh = logging.FileHandler(_log_file, mode="a", encoding="utf-8")
        _fh.setFormatter(_fmt)
        _sh = logging.StreamHandler(sys.stdout)
        _sh.setFormatter(_fmt)
        _stdlib_logger.addHandler(_fh)
        _stdlib_logger.addHandler(_sh)
        _stdlib_logger.setLevel(logging.INFO)

    mode_label = "MANUAL ENTRY" if args.manual else "AUTOMATED (Chrome + Plaid)"
    print()
    print("╔══════════════════════════════════════════════════════════╗")
    print(f"║  {COMPANY_NAME} -- Balance Fetch  {args.month}               ║")
    print(f"║  Mode: {mode_label:<50}║")
    print("╚══════════════════════════════════════════════════════════╝")

    if args.manual:
        all_balances = fetch_balances_manual(config)
        fetch_errors = []
    else:
        all_balances, fetch_errors = fetch_balances_automated(config, dry_run=args.dry_run)

    # ── Save output ───────────────────────────────────────────────
    output = {
        "month":      args.month,
        "fetched_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "mode":       "manual" if args.manual else "automated",
        "balances":   all_balances,
        "errors":     fetch_errors,
    }

    out_dir = BASE_DIR / "balances"
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f"{args.month}_balances.json"
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)

    if args.dry_run:
        print("  [DRY RUN] Skipping Cloud SQL balance write.")
    else:
        _persist_balances_to_db(args.month, config, all_balances, output["fetched_at"])

    total_ctrl = sum(v["control_balance"]  for v in all_balances.values())
    total_oper = sum(v["operating_balance"] for v in all_balances.values())
    # Escrow is reported separately, never folded into operating: it is reserved
    # cash, and some of it may be spoken for (Maplewood's escrow holds an EPC
    # payable). Omitting it entirely was worse though — the run scraped and
    # persisted a $1.28M account and then printed totals that didn't mention it.
    total_escr = sum(v.get("escrow_balance") or 0 for v in all_balances.values())

    print()
    print("=" * 60)
    print(f"  Balances saved → {out_file.name}")
    print(f"  Total control balances:   ${total_ctrl:>14,.2f}")
    print(f"  Total operating balances: ${total_oper:>14,.2f}")
    if total_escr:
        print(f"  Total escrow balances:    ${total_escr:>14,.2f}  "
              f"(reserved — see reserve manager for what is actually available)")
    print(f"  LLCs fetched: {len(all_balances)} / {len(config['llcs'])}")
    print("=" * 60)

if __name__ == "__main__":
    main()
