"""
debug_qbo_dates.py — Show transaction counts by year/type in QBO.

Helps diagnose why 2026 transactions aren't appearing.

Usage:
    python3 modules/ar-checker/scripts/debug_qbo_dates.py
"""

import base64
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

SCRIPT_DIR  = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.qbo_creds import save_creds

CREDS_PATH  = SCRIPT_DIR.parent.parent.parent / "credentials" / "qbo-creds.json"  # canonical (2026-06-12)
QBO_BASE    = "https://quickbooks.api.intuit.com/v3/company"
TOKEN_URL   = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"

def refresh_token(creds):
    credentials = base64.b64encode(
        f"{creds['client_id']}:{creds['client_secret']}".encode()
    ).decode()
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": creds["refresh_token"],
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, headers={
        "Authorization": f"Basic {credentials}",
        "Content-Type":  "application/x-www-form-urlencoded",
        "Accept":        "application/json",
    }, method="POST")
    with urllib.request.urlopen(req) as resp:
        tokens = json.loads(resp.read())
    creds["access_token"]  = tokens["access_token"]
    creds["refresh_token"] = tokens.get("refresh_token", creds["refresh_token"])
    save_creds(creds)
    return creds

def qbo_query(realm_id, token, sql, max_results=1000):
    encoded = urllib.parse.quote(f"{sql} STARTPOSITION 1 MAXRESULTS {max_results}")
    url = f"{QBO_BASE}/{realm_id}/query?query={encoded}&minorversion=65"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept":        "application/json",
    })
    with urllib.request.urlopen(req) as resp:
        data = json.loads(resp.read())
    qr = data.get("QueryResponse", {})
    for key, val in qr.items():
        if isinstance(val, list):
            return val
    return []

def main():
    creds = json.loads(CREDS_PATH.read_text())
    print("Refreshing token...")
    creds = refresh_token(creds)
    token    = creds["access_token"]
    realm_id = creds["realm_id"]
    print(f"Connected to: {creds.get('company_name', realm_id)}\n")

    print(f"{'Type':<15}  {'Total':>6}  {'By year (count)'}")
    print("-" * 65)

    for txn_type in ["Payment", "Deposit", "SalesReceipt", "Transfer", "JournalEntry"]:
        try:
            txns = qbo_query(realm_id, token,
                f"SELECT TxnDate, TotalAmt FROM {txn_type} ORDER BY TxnDate DESC")
            if not txns:
                print(f"{txn_type:<15}  {'0':>6}")
                continue

            dates = [t.get("TxnDate", "")[:4] for t in txns]
            years = {}
            for y in dates:
                if y:
                    years[y] = years.get(y, 0) + 1

            latest = next((t.get("TxnDate","") for t in txns if t.get("TxnDate")), "?")
            year_str = "  ".join(f"{y}:{n}" for y, n in sorted(years.items()))
            print(f"{txn_type:<15}  {len(txns):>6}  {year_str}  (latest: {latest})")

        except Exception as e:
            print(f"{txn_type:<15}  ERROR: {e}")

    # Also show the 5 most recent Payments so we can see their dates
    print("\n--- 10 most recent Payment transactions ---")
    try:
        recent = qbo_query(realm_id, token,
            "SELECT TxnDate, TotalAmt, CustomerRef FROM Payment ORDER BY TxnDate DESC",
            max_results=10)
        for p in recent:
            customer = p.get("CustomerRef", {}).get("name", "?")
            print(f"  {p.get('TxnDate','?')}  ${float(p.get('TotalAmt',0)):>10,.2f}  {customer}")
    except Exception as e:
        print(f"  ERROR: {e}")

if __name__ == "__main__":
    main()
