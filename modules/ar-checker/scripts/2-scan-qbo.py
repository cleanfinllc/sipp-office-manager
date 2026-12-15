"""
2_scan_qbo.py — Pull deposit transactions from QuickBooks Online API.

Replaces 2_scan_bank.py (PDF parsing) with direct QBO API calls.
Handles token refresh automatically. Stores results in the same
bank_deposits table format so Steps 3 and 4 are unchanged.

Prerequisites:
    python scripts\\setup_qbo_auth.py   (run once to authorise)

Usage:
    python scripts\\2_scan_qbo.py
    python scripts\\2_scan_qbo.py --year 2026
    python scripts\\2_scan_qbo.py --llc "Example Project Co"
    python scripts\\2_scan_qbo.py --rescan
    python scripts\\2_scan_qbo.py --list-accounts   # debug: show all QBO bank accounts

How matching works:
    QBO bank accounts are matched to ar-config.json LLC accounts by
    account number suffix (last 4 digits). The QBO account Name and
    AcctNum fields are searched for a match.
"""

import argparse
import base64
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR  = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
from core.qbo_creds import save_creds
from core.qbo_query import qbo_query as _qbo_query
CONFIG_PATH = module_config_path("ar-checker", "ar-config.json")
CREDS_PATH  = SCRIPT_DIR.parent.parent.parent / "credentials" / "qbo-creds.json"  # canonical (2026-06-12)

TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"

MONTH_MAP = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December",
}

# ---------------------------------------------------------------------------
# OAuth token management
# ---------------------------------------------------------------------------

def _load_creds() -> dict:
    if not CREDS_PATH.exists():
        print("ERROR: qbo-creds.json not found.")
        print("Run first:  python scripts\\setup_qbo_auth.py")
        sys.exit(1)
    return json.loads(CREDS_PATH.read_text(encoding="utf-8-sig"))

def _save_creds(creds: dict):
    # core/qbo_creds.py owns persistence + the Secret Manager write-back. The
    # private copy this replaced gated on CLOUD_RUN=1 — which the compose
    # entrypoint exports locally too — and defaulted PROJECT_ID to a
    # placeholder (see core/cloud_runtime.py for the trap).
    save_creds(creds, CREDS_PATH)

def _refresh_token(creds: dict) -> dict:
    """Exchange refresh token for a new access token. Updates creds in place."""
    credentials = base64.b64encode(
        f"{creds['client_id']}:{creds['client_secret']}".encode()
    ).decode()

    data = urllib.parse.urlencode({
        "grant_type":    "refresh_token",
        "refresh_token": creds["refresh_token"],
    }).encode()

    req = urllib.request.Request(
        TOKEN_URL,
        data=data,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type":  "application/x-www-form-urlencoded",
            "Accept":        "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            tokens = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        print(f"ERROR refreshing token: {e.code} {body}")
        print("Run setup_qbo_auth.py to re-authorise.")
        sys.exit(1)

    creds["access_token"]  = tokens["access_token"]
    creds["refresh_token"] = tokens.get("refresh_token", creds["refresh_token"])
    _save_creds(creds)
    return creds

# ---------------------------------------------------------------------------
# QBO API helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Account mapping: QBO accounts → AR_CONFIG LLC + account role
# ---------------------------------------------------------------------------

def _build_account_map(qbo_accounts: list, cfg: dict) -> dict:
    """
    Match QBO bank account objects to AR_CONFIG LLC entries by account number.

    Returns: {qbo_account_id: {"llc": name, "role": role, "bank": bank, "acct_number": ...}}
    """
    # Build a lookup: last-4 suffix → (project_co, acct_cfg)
    suffix_map: dict[str, list] = {}
    for project_co, llc_cfg in cfg["llcs"].items():
        for acct in llc_cfg["receiving_accounts"]:
            num = acct["account_number"].replace("X", "").replace("x", "").strip()
            # Use last 4 digits as matching key
            suffix = num[-4:] if len(num) >= 4 else num
            suffix_map.setdefault(suffix, []).append((project_co, acct))

    account_map = {}
    for qbo_acct in qbo_accounts:
        qbo_id   = qbo_acct.get("Id")
        qbo_name = qbo_acct.get("Name", "")
        qbo_num  = qbo_acct.get("AcctNum", "")  # account number field in QBO

        # Try matching by AcctNum field first, then by Name
        matched = None
        for suffix, entries in suffix_map.items():
            if (qbo_num and suffix in qbo_num) or suffix in qbo_name.replace(" ", ""):
                # Take the first match (there should only be one per suffix)
                matched = entries[0]
                break

        if matched:
            project_co, acct_cfg = matched
            account_map[qbo_id] = {
                "llc":        project_co,
                "role":       acct_cfg["role"],
                "bank":       acct_cfg["bank"],
                "acct_number": acct_cfg["account_number"],
                "qbo_name":   qbo_name,
            }

    return account_map

# ---------------------------------------------------------------------------
# Deposit extraction
# ---------------------------------------------------------------------------

def _parse_date(txn_date_str: str) -> tuple:
    """Return (txn_month, txn_year) from a YYYY-MM-DD string."""
    if txn_date_str:
        try:
            parts = txn_date_str.split("-")
            return int(parts[1]), int(parts[0])
        except Exception:
            pass
    return None, None

def _parse_qbo_deposit(deposit: dict, account_map: dict) -> list:
    """
    Parse a QBO Deposit object into one or more bank_deposit rows.

    A QBO Deposit can contain multiple line items (e.g., several cheques
    deposited together). We store the total as one row keyed by the
    deposit's DepositToAccount.
    """
    rows = []

    txn_date_str = deposit.get("TxnDate", "")
    total_amt    = float(deposit.get("TotalAmt", 0))
    memo         = deposit.get("PrivateNote", "")
    doc_num      = deposit.get("DocNumber", "")

    deposit_acct_ref = deposit.get("DepositToAccountRef", {})
    acct_id          = deposit_acct_ref.get("value")
    acct_name        = deposit_acct_ref.get("name", "")

    if not acct_id or total_amt <= 0:
        return rows
    if acct_id not in account_map:
        return rows

    acct_info = account_map[acct_id]

    if not memo:
        line_descs = []
        for line in deposit.get("Line", []):
            detail = line.get("DepositLineDetail", {})
            entity = detail.get("Entity", {})
            name   = entity.get("name", "")
            if name:
                line_descs.append(name)
            elif line.get("Description"):
                line_descs.append(line["Description"])
        memo = "; ".join(line_descs[:3]) if line_descs else acct_name
        if doc_num:
            memo = f"#{doc_num} {memo}".strip()

    txn_month, txn_year = _parse_date(txn_date_str)

    rows.append({
        "entity":         acct_info["llc"],
        "bank":           acct_info["bank"],
        "account_number": acct_info["acct_number"],
        "account_role":   acct_info["role"],
        "txn_date":       txn_date_str,
        "txn_month":      txn_month,
        "txn_year":       txn_year,
        "description":    memo[:200],
        "amount":         total_amt,
        "qbo_id":         f"deposit/{deposit.get('Id')}",
    })
    return rows

def _parse_qbo_salesreceipt(txn: dict, account_map: dict) -> list:
    """Parse a QBO SalesReceipt into a bank_deposit row (money-in, no AR)."""
    rows = []

    txn_date_str = txn.get("TxnDate", "")
    total_amt    = float(txn.get("TotalAmt", 0))
    doc_num      = txn.get("DocNumber", "")
    customer     = txn.get("CustomerRef", {}).get("name", "")
    memo         = txn.get("PrivateNote", "") or customer or doc_num

    deposit_acct_ref = txn.get("DepositToAccountRef", {})
    acct_id          = deposit_acct_ref.get("value")

    if not acct_id or total_amt <= 0:
        return rows
    if acct_id not in account_map:
        return rows

    acct_info = account_map[acct_id]
    txn_month, txn_year = _parse_date(txn_date_str)

    if doc_num and customer:
        memo = f"#{doc_num} {customer}"
    elif customer:
        memo = customer

    rows.append({
        "entity":         acct_info["llc"],
        "bank":           acct_info["bank"],
        "account_number": acct_info["acct_number"],
        "account_role":   acct_info["role"],
        "txn_date":       txn_date_str,
        "txn_month":      txn_month,
        "txn_year":       txn_year,
        "description":    memo[:200],
        "amount":         total_amt,
        "qbo_id":         f"salesreceipt/{txn.get('Id')}",
    })
    return rows

def _parse_qbo_payment(txn: dict, account_map: dict) -> list:
    """Parse a QBO Payment (customer payment applied to invoice) into a bank_deposit row."""
    rows = []

    txn_date_str = txn.get("TxnDate", "")
    total_amt    = float(txn.get("TotalAmt", 0))
    doc_num      = txn.get("DocNumber", "")
    customer     = txn.get("CustomerRef", {}).get("name", "")
    memo         = txn.get("PrivateNote", "") or customer or doc_num

    deposit_acct_ref = txn.get("DepositToAccountRef", {})
    acct_id          = deposit_acct_ref.get("value")

    if not acct_id or total_amt <= 0:
        return rows
    if acct_id not in account_map:
        return rows

    acct_info = account_map[acct_id]
    txn_month, txn_year = _parse_date(txn_date_str)

    if doc_num and customer:
        memo = f"#{doc_num} {customer}"
    elif customer:
        memo = customer

    rows.append({
        "entity":         acct_info["llc"],
        "bank":           acct_info["bank"],
        "account_number": acct_info["acct_number"],
        "account_role":   acct_info["role"],
        "txn_date":       txn_date_str,
        "txn_month":      txn_month,
        "txn_year":       txn_year,
        "description":    memo[:200],
        "amount":         total_amt,
        "qbo_id":         f"payment/{txn.get('Id')}",
    })
    return rows

# ---------------------------------------------------------------------------
# Main scan
# ---------------------------------------------------------------------------

def scan_qbo(cfg: dict, conn, args):
    scan_years  = set(args.year) if args.year else set(cfg["scan_years"])
    target_llc  = args.llc
    now_iso     = datetime.now(timezone.utc).isoformat()

    # --- Auth ---
    creds = _load_creds()
    print("Refreshing QBO access token...")
    creds = _refresh_token(creds)
    token     = creds["access_token"]
    realm_id  = creds["realm_id"]
    print(f"Connected to: {creds.get('company_name', realm_id)}\n")

    # --- Get all QBO bank accounts ---
    print("Fetching QBO bank account list...")
    qbo_accounts = _qbo_query(
        realm_id, token,
        "SELECT * FROM Account WHERE AccountType = 'Bank' AND Active = true",
    )
    print(f"  Found {len(qbo_accounts)} active bank accounts in QBO")

    if args.list_accounts:
        print("\n  All QBO bank accounts:")
        for a in qbo_accounts:
            print(f"    [{a.get('Id'):>4}]  AcctNum={a.get('AcctNum',''):>15}  {a.get('Name')}")
        print()

    # --- Map QBO accounts to our LLCs ---
    account_map = _build_account_map(qbo_accounts, cfg)

    if not account_map:
        print("WARNING: No QBO accounts matched to ar-config.json.")
        print("Run with --list-accounts to see all QBO accounts, then")
        print("check that account numbers in ar-config.json match.")
        return 0, 0

    print(f"  Matched {len(account_map)} QBO accounts to AR_CONFIG LLCs:")
    for qbo_id, info in account_map.items():
        print(f"    [{qbo_id:>4}] {info['qbo_name']:35s} -> {info['llc']} ({info['role']})")
    print()

    # --- Query all money-in transaction types for each year ---
    # QBO splits credit transactions across Deposit, SalesReceipt, and Payment.
    # Bank feed items accepted in QBO land as one of these three types.
    TXN_TYPES = [
        ("Deposit",       _parse_qbo_deposit),
        ("SalesReceipt",  _parse_qbo_salesreceipt),
        ("Payment",       _parse_qbo_payment),
    ]

    inserted = 0
    skipped  = 0
    errors   = 0

    for year in sorted(scan_years):
        start_date = f"{year}-01-01"
        end_date   = f"{year}-12-31"

        print(f"Querying QBO transactions for {year} ({start_date} to {end_date})...")

        year_rows = []
        for txn_type, parser in TXN_TYPES:
            try:
                txns = _qbo_query(
                    realm_id, token,
                    f"SELECT * FROM {txn_type} "
                    f"WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'",
                )
                print(f"  {txn_type:15s}: {len(txns):4d} transactions")
                for txn in txns:
                    year_rows.extend(parser(txn, account_map))
                time.sleep(0.3)
            except RuntimeError as e:
                print(f"  ERROR querying {txn_type}: {e}")
                errors += 1

        print(f"  → {len(year_rows)} total money-in rows matched to our accounts")

        for row in year_rows:
            if target_llc and row["entity"] != target_llc:
                continue

            qbo_ref = f"qbo://{realm_id}/{row['qbo_id']}"

            existing = conn.execute(
                "SELECT id FROM bank_deposits WHERE pdf_path = ?", (qbo_ref,)
            ).fetchone()

            if existing and not args.rescan:
                skipped += 1
                continue

            if existing and args.rescan:
                # Delete child rows first to satisfy FK constraints (schema v2)
                dep_ids = [
                    r[0] for r in conn.execute(
                        "SELECT id FROM bank_deposits WHERE pdf_path = ?", (qbo_ref,)
                    ).fetchall()
                ]
                if dep_ids:
                    ph = ",".join("?" * len(dep_ids))
                    conn.execute(
                        f"DELETE FROM deposit_invoice_links WHERE deposit_id IN ({ph})",
                        dep_ids
                    )
                    conn.execute(
                        f"UPDATE ar_matches SET deposit_id=NULL, match_status='unmatched',"
                        f" match_type='individual', matched_at=CURRENT_TIMESTAMP"
                        f" WHERE deposit_id IN ({ph}) AND match_status != 'manual'",
                        dep_ids
                    )
                conn.execute(
                    "DELETE FROM bank_deposits WHERE pdf_path = ?", (qbo_ref,)
                )

            conn.execute(
                "INSERT INTO bank_deposits "
                "(entity, bank, account_number, account_role, "
                " txn_date, txn_month, txn_year, description, amount, "
                " statement_month, statement_year, pdf_path, parse_status, scanned_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'ok',?)",
                (
                    row["entity"], row["bank"], row["account_number"],
                    row["account_role"], row["txn_date"],
                    row["txn_month"], row["txn_year"],
                    row["description"], row["amount"],
                    row["txn_month"], row["txn_year"],
                    qbo_ref, now_iso,
                ),
            )
            inserted += 1

        conn.execute(
            "INSERT INTO scan_log "
            "(scan_type, pdf_path, status, message, scanned_at) "
            "VALUES ('bank', ?, 'ok', ?, ?)",
            (
                f"qbo://{realm_id}/{year}",
                f"{len(year_rows)} QBO rows matched, {inserted} inserted",
                now_iso,
            ),
        )
        conn.commit()
        time.sleep(0.5)

    print(
        f"\nQBO scan complete: {inserted} deposits inserted, "
        f"{skipped} skipped, {errors} errors"
    )
    return inserted, errors

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Pull deposit transactions from QuickBooks Online"
    )
    parser.add_argument("--year",   type=int, nargs="+", help="Limit to specific year(s)")
    parser.add_argument("--llc",    type=str, help="Limit to a single LLC")
    parser.add_argument("--rescan", action="store_true", help="Re-pull already-imported deposits")
    parser.add_argument(
        "--list-accounts", dest="list_accounts", action="store_true",
        help="Print all QBO bank accounts and exit (useful for debugging account mapping)",
    )
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    sys.path.insert(0, str(SCRIPT_DIR))
    from db_init import get_db
    db_path = PROJECT_DIR / cfg["db_path"]
    conn    = get_db(str(db_path))

    print(f"Database: {db_path}")
    print(f"Scanning QBO deposits for years: {args.year or cfg['scan_years']}\n")

    scan_qbo(cfg, conn, args)
    conn.close()

if __name__ == "__main__":
    main()
