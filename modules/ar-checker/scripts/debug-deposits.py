"""
debug_deposits.py — Show what bank deposits are actually in the DB per LLC.
Helps diagnose why invoices aren't matching.

Usage:
    python scripts\debug_deposits.py
"""
import json
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).parent.parent

# Make project root importable for db.connection
sys.path.insert(0, str(PROJECT_DIR.parent.parent))

from db.connection import get_connection

conn = get_connection("ar")

print("=" * 70)
print("DEPOSITS BY LLC + YEAR")
print("=" * 70)
for r in conn.execute("""
    SELECT entity, txn_year, COUNT(*) n,
           MIN(amount) mn, MAX(amount) mx, ROUND(SUM(amount),2) tot
    FROM bank_deposits
    GROUP BY entity, txn_year
    ORDER BY entity, txn_year
""").fetchall():
    r = dict(r)
    print(f"  {r['entity'][:38]:38s}  {r['txn_year']}  "
          f"n={r['n']:3d}  ${r['mn']:>10,.2f}–${r['mx']:>10,.2f}  "
          f"total=${r['tot']:>12,.2f}")

cfg = json.loads((PROJECT_DIR / "ar-config.json").read_text())
llcs = list(cfg.get("llcs", {}).keys())
for llc in llcs:
    print(f"\n{'='*70}")
    print(f"  {llc}")
    print(f"{'='*70}")
    rows = conn.execute("""
        SELECT txn_date, account_role, amount, description
        FROM bank_deposits WHERE entity = ?
        ORDER BY txn_date
    """, (llc,)).fetchall()
    if not rows:
        print("  (no deposits found)")
    for r in rows:
        r = dict(r)
        print(f"  {r['txn_date']}  [{r['account_role']:12s}]  "
              f"${r['amount']:>10,.2f}  {r['description'][:55]}")

conn.close()