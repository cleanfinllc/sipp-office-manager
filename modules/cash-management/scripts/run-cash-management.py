"""
Monthly Cash Management Pipeline
Orchestrator: runs Steps 1 -> 2 -> 3

Usage:
  python scripts/run_cash_management.py                  # auto next-month, automated balance fetch
  python scripts/run_cash_management.py --month 2026-05  # specific payment month
  python scripts/run_cash_management.py --manual         # manual balance entry instead of automation
  python scripts/run_cash_management.py --skip-balances  # reuse today's existing balance file
  python scripts/run_cash_management.py --send           # send email immediately (no draft)
  python scripts/run_cash_management.py --dry-run        # fetch balances, build report, email — skip DB writes
"""

import argparse
import subprocess
import sys
import json
import structlog
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).parent.parent

# -- Company config -----------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
from core.config_loader import get_config
from db.connection import get_connection as _get_db_conn
_company     = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))
LOG_DIR  = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

def _balances_already_fetched_today(month: str, n_llcs: int) -> bool:
    """Return True if all LLC balances for this month were fetched today (DB check)."""
    try:
        today = datetime.today().strftime("%Y-%m-%d")
        conn = _get_db_conn("office_manager")
        cur = conn.execute(
            "SELECT COUNT(DISTINCT project_co) AS n FROM cash_balances "
            "WHERE month = ? AND fetched_at::date::text = ?",
            (month, today),
        )
        row = cur.fetchone()
        conn.close()
        return row is not None and row["n"] >= n_llcs
    except Exception:
        return False

def next_month_str() -> str:
    """Return YYYY-MM for the month after today."""
    today = datetime.today()
    if today.month == 12:
        return f"{today.year + 1}-01"
    return f"{today.year}-{today.month + 1:02d}"

def prev_month_str(month: str) -> str:
    """Return YYYY-MM for the month before the given month."""
    y, m = int(month[:4]), int(month[5:7])
    if m == 1:
        return f"{y - 1}-12"
    return f"{y}-{m - 1:02d}"

# ══════════════════════════════════════════════════════════════════
#  PAYMENTS: seed / fallback
# ══════════════════════════════════════════════════════════════════

def _ensure_payments_in_db(month: str, config: dict, logger: object) -> bool:
    """Ensure cash_payments rows exist for `month`.

    Strategy:
      1. Check DB — if rows exist for this month, done.
      2. Seed from local JSON file (payments/{month}_payments.json) if present.
      3. Fallback: copy previous month's payments from DB.
      4. Error if nothing available.

    Returns True if payments are available (in DB or local JSON).
    """
    n_llcs = len(config.get("llcs", {}))

    db_available = True

    # 1. Check DB
    try:
        conn = _get_db_conn("office_manager")
        cur = conn.execute(
            "SELECT COUNT(*) AS n FROM cash_payments WHERE month = ?", (month,)
        )
        row = cur.fetchone()
        conn.close()
        if row and row["n"] >= n_llcs:
            logger.info(f"Payments for {month} found in DB ({row['n']} rows)")
            return True
    except Exception as e:
        logger.warning(f"DB not available — will use local JSON files ({e})")
        db_available = False

    # 2. Seed from local JSON file into DB (if DB is available)
    json_file = BASE_DIR / "payments" / f"{month}_payments.json"
    if json_file.exists():
        if db_available:
            seeded = _seed_payments_from_json(month, json_file, logger)
            if seeded >= n_llcs:
                return True
            logger.info(f"  Seeded {seeded}/{n_llcs} from JSON — trying fallback for rest")
        else:
            # DB unavailable — just verify the JSON file has enough LLCs
            try:
                with open(json_file, encoding="utf-8") as f:
                    data = json.load(f)
                n_json = sum(1 for k in data if not k.startswith("_"))
                if n_json >= n_llcs:
                    logger.info(f"Payments for {month} from local JSON ({n_json} LLCs, DB unavailable)")
                    return True
            except Exception:
                pass

    # 3. Fallback: copy previous month from DB (only if DB available)
    if not db_available:
        logger.error("DB unavailable and no local JSON — cannot proceed.")
        return False

    prev = prev_month_str(month)
    try:
        conn = _get_db_conn("office_manager")
        cur = conn.execute(
            "SELECT project_co, payment_type, amount, payee, due_day, notes "
            "FROM cash_payments WHERE month = ?", (prev,)
        )
        prev_rows = cur.fetchall()

        if not prev_rows:
            conn.close()
            logger.error(f"No payments in DB for {prev} either — cannot proceed.")
            return False

        # Also check which LLCs we still need
        cur2 = conn.execute(
            "SELECT project_co FROM cash_payments WHERE month = ?", (month,)
        )
        existing = {r["project_co"] for r in cur2.fetchall()}

        filled = 0
        carried = []
        for r in prev_rows:
            if r["project_co"] in existing:
                continue
            amount, notes, source = plan_fallback_payment(
                dict(r), _schedule_amount(r["project_co"], month), month, prev)
            if source != "schedule":
                carried.append(r["project_co"])
            conn.execute(
                "INSERT INTO cash_payments (month, project_co, payment_type, amount, payee, due_day, notes, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (month, r["project_co"], r["payment_type"], amount,
                 r["payee"], r["due_day"], notes, source),
            )
            filled += 1
        conn.commit()
        conn.close()
        logger.info(f"  ✓ Fallback: {filled} payment(s) for {month} "
                    f"({filled - len(carried)} from schedule)")
        if carried:
            logger.warning(f"  {len(carried)} payment(s) CARRIED FORWARD from {prev} "
                           f"without a schedule row - verify rent steps: "
                           f"{', '.join(carried)}")
        return filled > 0 or len(existing) >= n_llcs

    except Exception as e:
        logger.error(f"Payment fallback from DB failed: {e}")
        return False

def _schedule_amount(project_co: str, month: str) -> float | None:
    """The scheduled payment for ``project_co`` in ``month`` (YYYY-MM), or None.

    Lease rent (slb_schedule) plus debt service (debt_schedule) due that month.
    None when neither schedule has a row for the month — the caller must then
    say the amount was carried, not seeded. Rent steps up over a lease's life,
    so last month's amount is not this month's.
    """
    y, m = int(month[:4]), int(month[5:7])
    try:
        conn = _get_db_conn("finance")
        try:
            rent = conn.execute(
                """SELECT COUNT(*) AS n, SUM(s.rent_due) AS total FROM slb_schedule s
                   JOIN sale_leasebacks slb ON s.slb_id = slb.slb_id
                   WHERE slb.project_co = ? AND EXTRACT(YEAR FROM s.due_date) = ?
                     AND EXTRACT(MONTH FROM s.due_date) = ?""",
                (project_co, y, m)).fetchone()
            debt = conn.execute(
                """SELECT COUNT(*) AS n,
                          SUM(COALESCE(ds.principal_payment, 0)
                              + COALESCE(ds.interest_payment, 0)) AS total
                   FROM debt_schedule ds
                   JOIN debt_instruments di ON ds.instrument_id = di.id
                   WHERE di.project_co = ? AND EXTRACT(YEAR FROM ds.payment_date) = ?
                     AND EXTRACT(MONTH FROM ds.payment_date) = ?""",
                (project_co, y, m)).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    if not (int(rent["n"] or 0) or int(debt["n"] or 0)):
        return None
    return round(float(rent["total"] or 0) + float(debt["total"] or 0), 2)


def plan_fallback_payment(prev_row: dict, sched_amount: float | None,
                          month: str, prev: str) -> tuple[float, str, str]:
    """(amount, notes, source) for one fallback payment row.

    Seeded from the schedule when it covers the month; otherwise carried from
    the previous month AND FLAGGED in the notes, so a stepped rent is never
    silently copied forward as if it were verified.
    """
    old_notes = (prev_row.get("notes") or "").strip()
    if sched_amount is not None:
        note = f"seeded from payment schedule for {month}"
        if prev_row.get("amount") is not None and round(float(prev_row["amount"]), 2) != sched_amount:
            note += f" (was {float(prev_row['amount']):,.2f} in {prev})"
        return sched_amount, (old_notes + " | " + note).strip(" |"), "schedule"
    note = f"CARRIED FORWARD from {prev} - no schedule row for {month}; verify rent step"
    return prev_row["amount"], (old_notes + " | " + note).strip(" |"), f"fallback_from_{prev}"


def _seed_payments_from_json(month: str, json_file: Path, logger: object) -> int:
    """Seed cash_payments from a local JSON file. Returns count inserted."""
    try:
        with open(json_file, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logger.warning(f"Could not read {json_file.name}: {e}")
        return 0

    inserted = 0
    try:
        conn = _get_db_conn("office_manager")
        for project_co, pdata in data.items():
            if project_co.startswith("_"):
                continue  # skip metadata keys like _month, _note
            conn.execute(
                "INSERT INTO cash_payments (month, project_co, payment_type, amount, payee, due_day, notes, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (month, project_co) DO UPDATE SET "
                "  amount = EXCLUDED.amount, payment_type = EXCLUDED.payment_type, "
                "  payee = EXCLUDED.payee, due_day = EXCLUDED.due_day, "
                "  notes = EXCLUDED.notes, source = EXCLUDED.source, updated_at = NOW()",
                (month, project_co,
                 pdata.get("payment_type", "sale_leaseback"),
                 pdata.get("amount", 0),
                 pdata.get("payee", ""),
                 pdata.get("due_day", 25),
                 pdata.get("notes", ""),
                 "seed_from_json"),
            )
            inserted += 1
        conn.commit()
        conn.close()
        logger.info(f"  ✓ Seeded {inserted} payment(s) from {json_file.name} → DB")
    except Exception as e:
        logger.warning(f"DB seed failed: {e}")

    return inserted

def _payment_entry(r) -> dict:
    """One cash_payments row as build-report.py's payments JSON reads it."""
    return {
        "payment_type": r["payment_type"],
        "amount": float(r["amount"]) if r["amount"] else 0,
        "payee": r["payee"] or "",
        "due_day": r["due_day"] or 25,
        "notes": r["notes"] or "",
        "source": r["source"] or "",
    }


def dry_run_payments_file(month: str) -> Path:
    """Where a dry run puts its planned payments — NEVER the canonical file.

    payments/{month}_payments.json is a SEED source: a real run upserts it into
    cash_payments. A dry run's plan written there would be loaded into the
    database by the next real run, so it goes to a name nothing seeds from.
    """
    return BASE_DIR / "payments" / f"{month}_payments.dryrun.json"


def _plan_payments_dry_run(month: str, config: dict, logger: object) -> Path | None:
    """Read-only twin of _ensure_payments_in_db for --dry-run.

    Builds the rows a real run would leave in cash_payments for ``month`` —
    the database's rows, the JSON seed upserted over them when the database is
    short, then the previous-month fallback via the same plan_fallback_payment
    — and writes them only to dry_run_payments_file(month), for the report.

    It used to be no twin at all: --dry-run is documented as "skip Cloud SQL
    writes", but the payments preflight ran before anything looked at the flag
    and both the JSON seed and the fallback INSERTed (OPEN_WORK §16).

    Returns the plan file, or None when no payments can be planned.
    """
    n_llcs = len(config.get("llcs", {}))
    prev = prev_month_str(month)
    planned: dict[str, dict] = {}
    prev_rows: list = []
    db_available = True
    try:
        conn = _get_db_conn("office_manager")
        try:
            for r in conn.execute(
                    "SELECT project_co, payment_type, amount, payee, due_day, notes, source "
                    "FROM cash_payments WHERE month = ?", (month,)).fetchall():
                planned[r["project_co"]] = _payment_entry(r)
            prev_rows = conn.execute(
                "SELECT project_co, payment_type, amount, payee, due_day, notes "
                "FROM cash_payments WHERE month = ?", (prev,)).fetchall()
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"[DRY RUN] DB not available — planning from local JSON only ({e})")
        db_available = False

    if len(planned) < n_llcs:
        json_file = BASE_DIR / "payments" / f"{month}_payments.json"
        if json_file.exists():
            try:
                with open(json_file, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                logger.warning(f"Could not read {json_file.name}: {e}")
                data = {}
            for project_co, pdata in data.items():
                if project_co.startswith("_"):
                    continue
                planned[project_co] = {
                    "payment_type": pdata.get("payment_type", "sale_leaseback"),
                    "amount": pdata.get("amount", 0),
                    "payee": pdata.get("payee", ""),
                    "due_day": pdata.get("due_day", 25),
                    "notes": pdata.get("notes", ""),
                    "source": "seed_from_json",
                }

    if len(planned) < n_llcs:
        if not db_available:
            logger.error("[DRY RUN] DB unavailable and no complete local JSON — cannot plan.")
            return None
        if not prev_rows and not planned:
            logger.error(f"[DRY RUN] No payments in DB for {prev} either — cannot plan.")
            return None
        for r in prev_rows:
            if r["project_co"] in planned:
                continue
            amount, notes, source = plan_fallback_payment(
                dict(r), _schedule_amount(r["project_co"], month), month, prev)
            planned[r["project_co"]] = {
                "payment_type": r["payment_type"],
                "amount": float(amount) if amount else 0,
                "payee": r["payee"] or "",
                "due_day": r["due_day"] or 25,
                "notes": notes,
                "source": source,
            }
            if source != "schedule":
                logger.warning(f"  [DRY RUN] {r['project_co']}: would be CARRIED FORWARD from {prev}")

    out = dry_run_payments_file(month)
    out.parent.mkdir(exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"_month": month,
                   "_note": "DRY RUN plan - NOT in the cash_payments table",
                   **planned}, f, indent=2)
    logger.info(f"[DRY RUN] Planned {len(planned)} payment(s) for {month} -> {out.name}; "
                "nothing written to the database")
    return out


def _ensure_payments_json(month: str, logger: object) -> bool:
    """Write payments/{month}_payments.json from DB (for build-report.py compatibility).

    Returns True if file was created/existed.
    """
    out_file = BASE_DIR / "payments" / f"{month}_payments.json"
    if out_file.exists():
        return True

    try:
        conn = _get_db_conn("office_manager")
        cur = conn.execute(
            "SELECT project_co, payment_type, amount, payee, due_day, notes, source "
            "FROM cash_payments WHERE month = ?",
            (month,),
        )
        rows = cur.fetchall()
        conn.close()

        if not rows:
            return False

        payments = {
            "_month": month,
            "_note": "Auto-generated from cash_payments DB table",
        }
        for r in rows:
            payments[r["project_co"]] = _payment_entry(r)

        out_file.parent.mkdir(exist_ok=True)
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(payments, f, indent=2)
        logger.info(f"  ✓ Wrote {out_file.name} from DB ({len(rows)} LLCs)")
        return True

    except Exception as e:
        logger.warning(f"Could not write payments JSON from DB: {e}")
        return False

# ══════════════════════════════════════════════════════════════════
#  LOGGING
# ══════════════════════════════════════════════════════════════════

def setup_logging(month: str) -> object:
    """Return a structlog logger for this run (configure_logging already called at startup)."""
    return structlog.get_logger("cash_mgmt")

# ══════════════════════════════════════════════════════════════════
#  STEP RUNNER
# ══════════════════════════════════════════════════════════════════

def run_step(name: str, script: str, extra_args: list, logger: object) -> bool:
    cmd = [sys.executable, str(BASE_DIR / "scripts" / script)] + extra_args
    logger.info(f"─── {name} ───")
    logger.info(f"Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=str(BASE_DIR))
    if result.returncode != 0:
        logger.error(f"{name} FAILED (exit {result.returncode})")
        return False
    logger.info(f"{name} completed OK")
    return True

# ══════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description=f"{COMPANY_NAME} Cash Management Pipeline")
    parser.add_argument("--month",         help="Payment month YYYY-MM (default: next calendar month)")
    parser.add_argument("--manual",        action="store_true", help="Manual balance entry (override: type balances yourself instead of automated fetch)")
    parser.add_argument("--skip-balances", action="store_true", help="Reuse existing balance JSON from today")
    parser.add_argument("--send",          action="store_true", help="Send email immediately, not as draft")
    parser.add_argument("--dry-run",       action="store_true", help="Skip Cloud SQL writes only — report and email still run")
    parser.add_argument("--no-email",      action="store_true", help="Skip email step")
    args = parser.parse_args()

    month = args.month or next_month_str()
    logger = setup_logging(month)

    # --dry-run: fetch balances & email normally, but skip Cloud SQL writes
    if args.dry_run:
        logger.info("[DRY RUN] Skipping Cloud SQL writes only — balances and email will run normally.")

    logger.info("=" * 60)
    logger.info(f"{COMPANY_NAME} Cash Management Pipeline -- {month}")
    logger.info(f"Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    if args.dry_run:
        logger.info("Mode   : DRY RUN")
    logger.info("=" * 60)

    # ── Preflight: check entities/banks config ─────────────
    # get_config resolves config/local/ first. Reading config/entities.json
    # directly returned the tracked template (one CHANGE_ME entity), so a
    # same-day re-run saw one LLC, skipped step 1, and the report rendered the
    # unfetched LLCs as $0.00.
    entities_cfg = get_config("entities")
    banks_cfg = get_config("banks")
    if not entities_cfg.get("entities") or not banks_cfg.get("banks"):
        logger.error("entities/banks config is empty - refusing to run on an "
                     "empty or placeholder tenant config")
        sys.exit(1)

    # Build config dict compatible with downstream code
    config = {
        "banks": {b["id"]: b for b in banks_cfg["banks"]},
        "llcs": {},
    }
    for entity in entities_cfg["entities"]:
        bank_id = entity.get("bank_id", "")
        if not bank_id:
            logger.warning(
                f"Skipping {entity.get('legal_name', '?')} — no bank_id in entities.json "
                f"(add bank_id to config/entities.json for this entity)"
            )
            continue
        config["llcs"][entity["legal_name"]] = {
            "bank": bank_id,
            "control_account_number": entity.get("control_account_number", ""),
            "operating_account_number": entity.get("operating_account_number", ""),
            "control_account_name": entity.get("control_account_name", ""),
            "operating_account_name": entity.get("operating_account_name", ""),
            "ppa_rate_per_kwh": entity.get("ppa_rate_per_kwh", 0),
            "system_kw_dc": entity.get("system_kw_dc", 0),
            "cf_default_pct": entity.get("cf_default_pct", 0),
            "daylight_hours_default": entity.get("daylight_hours_default", 13.5),
        }

    for project_co, data in config["llcs"].items():
        for field in ("control_account_number", "operating_account_number"):
            val = data.get(field, "")
            if val.startswith("FILL_IN") or val == "xxx":
                logger.warning(f"{project_co} → {field} not set ({val})")

    # ── Preflight: ensure payments exist (DB → JSON seed → prev month fallback) ──
    logger.info("─── Preflight: payments ───")
    plan_file = None
    if args.dry_run:
        # Plan the same rows, write none of them (OPEN_WORK §16).
        plan_file = _plan_payments_dry_run(month, config, logger)
        if plan_file is None:
            logger.error(f"Cannot plan payment data for {month}. Aborting.")
            sys.exit(1)
    else:
        payments_ok = _ensure_payments_in_db(month, config, logger)
        if not payments_ok:
            logger.error(f"Cannot find or create payment data for {month}. Aborting.")
            sys.exit(1)

        # Write payments JSON for build-report.py (which reads from file)
        _ensure_payments_json(month, logger)

    # ── Step 1: Fetch balances ────────────────────────────────────
    n_llcs = len(config.get("llcs", {}))
    if args.skip_balances:
        bal_file = BASE_DIR / "balances" / f"{month}_balances.json"
        if not bal_file.exists():
            logger.error(f"--skip-balances set but {bal_file} does not exist. Run without --skip-balances first.")
            sys.exit(1)
        logger.info(f"--skip-balances: reusing {bal_file}")
    elif not args.dry_run and not args.manual and _balances_already_fetched_today(month, n_llcs):
        logger.info(f"Balances for {month} already fetched today (DB check) — skipping Step 1.")
        logger.info("  Use --manual or delete today's DB rows to force a re-fetch.")
    else:
        step1_args = ["--month", month]
        if args.manual:
            step1_args.append("--manual")
            logger.info("Balance mode: manual entry")
        else:
            logger.info("Balance mode: automated (Chrome scrape + Plaid)")
        if args.dry_run:
            step1_args.append("--dry-run")
        ok = run_step("Step 1 — Fetch Balances", "1-fetch-balances.py",
                      step1_args, logger)
        if not ok:
            sys.exit(1)

    # ── Step 2: Build Excel report ────────────────────────────────
    step2_args = ["--month", month]
    if plan_file is not None:
        step2_args += ["--payments-file", str(plan_file)]
    ok = run_step("Step 2 — Build Excel Report", "2-build-report.py",
                  step2_args, logger)
    if not ok:
        sys.exit(1)

    # ── Step 3: Email report (always SEND — internal report) ──────
    if not args.no_email:
        email_args = ["--month", month, "--send"]
        ok = run_step("Step 3 — Email Report", "3-email-report.py",
                      email_args, logger)
        if not ok:
            sys.exit(1)
    else:
        logger.info("--no-email: skipping email step")

    logger.info("=" * 60)
    logger.info("Pipeline complete.")
    logger.info("=" * 60)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()