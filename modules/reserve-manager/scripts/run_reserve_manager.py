#!/usr/bin/env python3
"""
Reserve Manager — track DSRA, O&M, and maintenance reserve balances vs targets.

Steps:
  1. Read reserve_accounts from finance_db
  2. Fetch current balances via Plaid API (graceful degrade)
  3. Write reserve_balances snapshot (correct schema columns)
  4. Flag shortfalls via incident_tracker in om_db
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from core.money import parse_date
from core.run_health import RunHealth
from db.connection import get_connection

# A balance older than this is not today's balance. Cash management reads on the
# 25th, so 45 days tolerates one missed month-end read but not two. Override per
# reserve with account.max_age_days in reserves.json.
DEFAULT_MAX_AGE_DAYS = 45


def fetch_plaid_balance(access_token: str, account_ref: str | None = None) -> float | None:
    """Current balance for ONE named account, or None.

    ``account_ref`` matches either the Plaid ``account_id`` or the account
    ``mask`` (last four). Prefer the mask: it is what the bank config and the
    statements already use ("x3376"), a human can verify it at a glance, and it
    SURVIVES RE-LINKING. Re-authenticating an institution — after a password
    reset, say — mints a new access token and new account_ids, so a spec pinned
    to an account_id silently stops matching and the reserve goes UNKNOWN until
    someone notices.

    ``account_ref`` is required. Without it this used to iterate every access
    token and take the first that answered — so one unrelated account balance
    was stamped onto every reserve of every entity, and twelve Maplewood leases
    all reported the same $81,200.00. A reserve whose account cannot be
    identified is UNKNOWN, and returning None says so; returning some other
    account's money says something false.
    """
    if not account_ref:
        return None
    try:
        # The PyPI package "plaid-python" installs a module named `plaid`, and
        # authenticates with an api_key dict. This imported `plaid_python` and
        # passed username/password, so it raised ImportError on every single
        # call, printed "plaid-python not installed", and silently fell through
        # to the per-LLC cash_balances figure — which is how one number ended up
        # on all twelve Maplewood reserves. Plaid has never actually run here.
        import plaid
        from plaid.api.plaid_api import PlaidApi
        from plaid.model.accounts_balance_get_request import AccountsBalanceGetRequest

        from core.config_loader import config_path
        plaid_cfg = json.loads(config_path("plaid-config.json").read_text())
        configuration = plaid.Configuration(
            host=plaid.Environment.Production,
            api_key={"clientId": plaid_cfg["client_id"], "secret": plaid_cfg["secret"]},
        )
        client = PlaidApi(plaid.ApiClient(configuration))

        for _bank_key, token in (plaid_cfg.get("access_tokens") or {}).items():
            try:
                response = client.accounts_balance_get(
                    AccountsBalanceGetRequest(access_token=token))
            except Exception:
                continue
            for a in response.get("accounts", []):
                ref = str(account_ref).lstrip("xX*").lstrip("0") or str(account_ref)
                mask = str(a.get("mask") or "")
                if (str(a.get("account_id")) == str(account_ref)
                        or (mask and mask == ref)):
                    return float((a.get("balances") or {}).get("current") or 0)
        print(f"[WARN] Plaid account {account_ref!r} not found under any access token "
              f"(matched on account_id and mask)")
    except ImportError:
        print("[INFO] plaid-python not installed — cannot read live balances")
    except Exception as e:
        print(f"[WARN] Plaid balance fetch failed: {e}")
    return None


def _check_age(balance: float, as_of, today: date, max_age_days: int,
               source: str) -> tuple[float | None, str, date | None]:
    """(balance, source, as_of) or (None, reason, as_of) when too old/undated."""
    if as_of is None:
        return None, f"{source}: no as_of date — cannot tell how old it is", None
    age = (today - as_of).days
    if age > max_age_days:
        return None, (f"{source}: balance is {age} days old (as of {as_of}, "
                      f"max {max_age_days})"), as_of
    return balance, f"{source} as_of {as_of}", as_of


def resolve_balance(spec: dict, today: date | None = None
                    ) -> tuple[float | None, str, date | None]:
    """Resolve one reserve account's balance. Returns (balance, source, as_of).

    A balance with no date, or older than ``account.max_age_days`` (default
    DEFAULT_MAX_AGE_DAYS), is None — UNKNOWN — never "the last number we saw".
    """
    today = today or date.today()
    account = spec.get("account") or {}
    provider = (account.get("provider") or "none").lower()
    ref = account.get("account_ref")
    max_age = int(account.get("max_age_days") or DEFAULT_MAX_AGE_DAYS)
    if ref and "CHANGE_ME" in str(ref):
        ref = None

    if provider == "plaid":
        bal = fetch_plaid_balance(None, ref)
        if bal is not None:
            return bal, f"plaid:{ref} live", today
        return None, "plaid: account_ref unset or not found", None

    if provider == "cash_balances":
        # SunWest has no Plaid integration — that is why the Playwright scraper
        # exists. Its balances land in office_manager.cash_balances keyed by
        # account_number, so the reserve reads the escrow row from there.
        want = str(ref or "").lstrip("xX").lstrip("0")
        if not want:
            return None, "cash_balances: account_ref unset", None
        try:
            with get_connection("office_manager") as conn:
                row = conn.execute(
                    "SELECT balance, account_number, month, fetched_at, as_of_date "
                    "FROM cash_balances WHERE project_co = %s "
                    "  AND replace(lower(account_number), 'x', '') = %s "
                    "ORDER BY fetched_at DESC LIMIT 1",
                    (spec.get("project_co"), want),
                ).fetchone()
        except Exception as exc:
            return None, f"cash_balances: query failed ({exc})", None
        if row is None:
            return None, (f"cash_balances: no row for account {ref} — run "
                          f"modules/cash-management/scripts/1-fetch-balances.py"), None
        if row["balance"] is None:
            return None, f"cash_balances {row['account_number']}: balance not read", None
        as_of = parse_date(row["as_of_date"] or str(row["fetched_at"])[:10],
                           today=today)
        return _check_age(float(row["balance"]),
                          as_of, today, max_age,
                          f"cash_balances {row['account_number']} month {row['month']}")

    if provider == "manual":
        mb = account.get("manual_balance") or {}
        if mb.get("amount") is None:
            return None, "manual: no amount recorded", None
        return _check_age(float(mb["amount"]), parse_date(mb.get("as_of"), today=today),
                          today, max_age, "manual")

    return None, f"provider {provider!r}: no balance source", None


def null_unknown_reserves(llc: str, prefix: str, names, conn=None) -> int:
    """Clear current_balance on an entity's reserves whose balance is UNKNOWN.

    The previous run's number must not sit in ``current_balance`` for the lender
    pack to read as today's. History in reserve_balances is left alone.
    """
    if conn is None:
        # The context manager commits on a clean exit. A bare open/close rolls
        # the UPDATE back while the run prints "cleared".
        with get_connection("finance") as own:
            return null_unknown_reserves(llc, prefix, names, own)
    n = 0
    for name in names:
        conn.execute(
            "UPDATE reserve_accounts SET current_balance = NULL, updated_at = NOW() "
            "WHERE project_co = %s AND reserve_type = %s", (llc, f"{prefix}_{name}"))
        n += 1
    return n


def main():
    parser = argparse.ArgumentParser(description="Reserve Manager")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    from core.config_loader import get_config
    from core.finance.reserves import build_context, evaluate

    today = date.today()
    specs = [s for s in (get_config("reserves") or {}).get("reserves", [])
             if "CHANGE_ME" not in str(s.get("project_co", ""))]
    if not specs:
        print("[INFO] No reserve specs configured (config/local/reserves.json) — nothing to do")
        return 0

    leases = (get_config("leases") or {}).get("leases", [])
    shortfalls = []
    unknown = []
    health = RunHealth("reserve_manager")

    for spec in specs:
        llc = spec["project_co"]
        health.attempt()
        balance, source, as_of = resolve_balance(spec, today)
        try:
            res = evaluate(spec, balance, build_context(spec, leases, today))
        except ValueError as exc:
            print(f"[ERROR] {llc}: {exc}")
            unknown.append(llc)
            health.fail(f"{llc}: {exc}")
            continue

        prefix = spec.get("reserve_name", "reserve")
        print(f"\n=== {llc} ===")
        print(f"  balance source : {source}")

        if balance is None:
            # Unknown is not zero and is certainly not "funded". Say so and move
            # on rather than manufacturing a pass or a shortfall.
            print(f"  balance        : UNKNOWN — {len(res['components'])} reserve(s) "
                  f"requiring ${res['total_required']:,.2f} cannot be assessed")
            unknown.append(llc)
            health.fail(f"{llc}: reserve balance UNKNOWN ({source})")
            if not args.dry_run:
                n = null_unknown_reserves(llc, prefix, res["components"])
                print(f"  current_balance cleared on {n} reserve row(s) "
                      f"(UNKNOWN is not the last number seen)")
            continue

        print(f"  balance        : ${res['balance']:,.2f} (as of {as_of})")
        print(f"  deductions     : ${res['total_deductions']:,.2f}")
        print(f"  available      : ${res['available']:,.2f}")
        print(f"  required       : ${res['total_required']:,.2f} "
              f"across {len(res['components'])} reserve(s)")

        # THE aggregate test. Comparing the pooled balance against each target
        # individually — what this script used to do — passes every lease while
        # the entity is six figures short.
        if res["total_shortfall"] > 0:
            print(f"  ⚠️  AGGREGATE SHORTFALL: ${res['total_shortfall']:,.2f} "
                  f"({res['funded_pct']:.1f}% funded)")
            shortfalls.append({
                "project_co": llc,
                "reserve_type": f"{prefix} (aggregate)",
                "shortfall": res["total_shortfall"],
                "target": res["total_required"],
                "actual": res["available"],
            })
        else:
            print(f"  ✅ fully funded ({res['funded_pct']:.1f}%)")

        # target = 3 months' rent for that lease; actual = that lease's share of
        # what is actually in the account after the EPC payable comes off.
        print(f"     {'site':<26}{'target':>12}{'actual':>12}{'shortfall':>12}")
        print(f"     {'-' * 62}")
        for name, comp in sorted(res["components"].items(),
                                 key=lambda kv: -kv[1]["required"]):
            print(f"     {name:<26}{comp['required']:>12,.0f}"
                  f"{comp['allocated']:>12,.0f}{comp['shortfall']:>12,.0f}")
        print(f"     {'-' * 62}")
        print(f"     {'TOTAL':<26}{res['total_required']:>12,.0f}"
              f"{max(0.0, res['available']):>12,.0f}{res['total_shortfall']:>12,.0f}")

        if args.dry_run:
            continue

        # Persist the ALLOCATED share per reserve, not the pooled balance. The
        # old code wrote the whole account balance onto every row, which is why
        # all twelve Maplewood reserves read $81,200.00.
        with get_connection("finance") as conn:
            for name, comp in res["components"].items():
                reserve_type = f"{prefix}_{name}"
                row = conn.execute(
                    "SELECT id FROM reserve_accounts WHERE project_co = %s "
                    "AND reserve_type = %s", (llc, reserve_type)).fetchone()
                if not row:
                    print(f"  [skip] no reserve_accounts row for {reserve_type} "
                          f"— run scripts/sync_finance_terms.py")
                    continue
                conn.execute(
                    """INSERT INTO reserve_balances
                       (reserve_id, as_of_date, balance, contribution, withdrawal,
                        interest_earned)
                       VALUES (?, ?, ?, 0, 0, 0)
                       ON CONFLICT (reserve_id, as_of_date) DO UPDATE SET
                       balance = EXCLUDED.balance""",
                    (row["id"], today, comp["allocated"]))
                conn.execute(
                    "UPDATE reserve_accounts SET current_balance = ?, updated_at = NOW() "
                    "WHERE id = ?", (comp["allocated"], row["id"]))

    if unknown:
        print(f"\n[WARN] {len(unknown)} entity(ies) with an unreadable balance: "
              f"{', '.join(unknown)}")
        print("       Set account.account_ref in config/local/reserves.json to the "
              "Plaid account id, or record a manual_balance.")

    # Flag aggregate shortfalls as incidents in om_db.
    #
    # One OPEN incident per entity, refreshed in place. A reserve shortfall is a
    # standing condition, not an event: it persists until someone funds the
    # account. Inserting unconditionally meant every run raised another ticket
    # for the same gap — two runs half an hour apart produced #291 and #292 for
    # one shortfall, and the monthly schedule would add one a month forever.
    if shortfalls and not args.dry_run:
        opened = refreshed = 0
        for sf in shortfalls:
            details = (f"Reserve shortfall: {sf['shortfall']:.0f} below required "
                       f"{sf['target']:.0f} (available {sf['actual']:.0f})")
            with get_connection("om") as conn:
                existing = conn.execute(
                    "SELECT incident_id FROM incident_tracker "
                    "WHERE ae_site_name = %s AND fault_type = 'reserve_shortfall' "
                    "  AND status <> 'CLOSED' "
                    "ORDER BY incident_id DESC LIMIT 1",
                    (sf["project_co"],),
                ).fetchone()
                if existing:
                    # Update the amounts — the gap moves as the account is funded.
                    conn.execute(
                        "UPDATE incident_tracker SET fault_details = %s, updated_at = NOW() "
                        "WHERE incident_id = %s",
                        (details, existing["incident_id"]))
                    refreshed += 1
                    print(f"  incident #{existing['incident_id']} refreshed "
                          f"({sf['project_co']})")
                else:
                    conn.execute(
                        """INSERT INTO incident_tracker
                           (ae_site_name, ae_inverter_name, site_id, device_type, fault_type,
                            status, priority, fault_details, detected_at)
                           VALUES (?, ?,
                                   (SELECT site_id FROM site_registry WHERE project_co = ?),
                                   'reserve', 'reserve_shortfall', 'MONITORING',
                                   'NORMAL', ?, NOW())""",
                        (sf["project_co"], sf["reserve_type"], sf["project_co"], details))
                    opened += 1
        print(f"[WARN] reserve shortfall(s): {opened} opened, {refreshed} refreshed")

    print("\n=== Reserve Manager Complete ===")
    health.print_summary()
    return health.exit_code()


if __name__ == "__main__":
    sys.exit(main())
