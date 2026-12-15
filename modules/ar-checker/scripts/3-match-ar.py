"""
3_match_ar.py -- Match PPA invoices to bank deposits.

Four phases run in sequence:

  Phase 0 -- Noise and dedup
      Mark non-PPA entries (fees, balance lines, duplicates) so they are
      excluded from all matching phases.

  Phase 1 -- Individual  (1 deposit ~= 1 invoice)
      Standard 1:1 amount comparison within tolerance_pct.

  Phase 2 -- Consolidated  (1 deposit -> N consecutive invoices)
      One payment covers multiple months (e.g. a customer sends a single
      cheque for 2-3 months of a multi-site invoice).

  Phase 3 -- Split  (N deposits -> 1 invoice)
      Multiple installments add up to one invoice (e.g. a customer pays
      a multi-site invoice in 2-3 separate transfers).

Match statuses written to ar_matches:
  matched      -- individual 1:1 match within tolerance
  consolidated -- 1 deposit matched to multiple invoices
  split        -- multiple deposits matched to 1 invoice
  partial      -- best individual candidate is outside tolerance but < 10% delta
  unmatched    -- no match found across all phases
  manual       -- manually overridden (never touched by auto-match)

Usage:
    python scripts\\3_match_ar.py                  # process all unmatched invoices
    python scripts\\3_match_ar.py --rematch         # clear and redo all (excl. manual)
    python scripts\\3_match_ar.py --year 2026
    python scripts\\3_match_ar.py --llc "Example Project Co"
"""

import argparse
import calendar
import json
import sys
from datetime import date, datetime, timezone
from itertools import combinations
from pathlib import Path

SCRIPT_DIR  = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
CONFIG_PATH = module_config_path("ar-checker", "ar-config.json")

NOISE_KEYWORDS = [
    "BEGINNING BALANCE", "BEGINNING BAL", "BEG BAL", "BEG. BAL",
    "MINIMUM BALANCE", "MINIMUM BAL", "MIN BAL", "MIN. BAL",
    "WIRE FEE", "WIRE TRANSFER FEE", "TRANSFER FEE",
    "MONTHLY FEE", "MONTHLY SERVICE", "SERVICE CHARGE", "SERVICE FEE",
    "ACCOUNT FEE", "MAINTENANCE FEE", "ACCOUNT MAINTENANCE",
    "OVERDRAFT", "NSF FEE", "RETURNED ITEM",
    "INTEREST PAID", "INTEREST CREDIT", "INTEREST EARNED", "DIVIDEND",
]

MAX_SPLIT_DEPOSITS = 15
MAX_SPLIT_GROUP    = 3

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def month_range(start_year, start_month, window_months):
    result = []
    y, m = start_year, start_month
    for _ in range(window_months + 1):
        result.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1
    return result

def score_amount(invoice_amount, deposit_amount, tolerance_pct):
    # A zero, missing OR NEGATIVE invoice total is not something a deposit can
    # pay: with a negative denominator delta_pct was negative, which is always
    # <= tolerance, so a credit memo "matched" any deposit of any size.
    if invoice_amount is None or invoice_amount <= 0:
        return 0.0, "unmatched"
    delta_pct = abs(deposit_amount - invoice_amount) / invoice_amount * 100
    if delta_pct <= tolerance_pct:
        confidence = 1.0 - (delta_pct / max(tolerance_pct, 0.001)) * 0.1
        return round(confidence, 3), "matched"
    elif delta_pct <= 10.0:
        confidence = max(0.1, 0.7 - delta_pct / 20)
        return round(confidence, 3), "partial"
    return 0.0, "unmatched"

def days_to_pay(inv_year, inv_month, txn_date_str):
    if not txn_date_str:
        return None
    try:
        last_day = calendar.monthrange(inv_year, inv_month)[1]
        inv_end  = date(inv_year, inv_month, last_day)
        txn_dt   = date.fromisoformat(txn_date_str[:10])
        return (txn_dt - inv_end).days
    except Exception:
        return None

def _get_deposits_for_window(conn, project_co, search_window):
    ph = ",".join("(?,?)" for _ in search_window)
    params = [x for ym in search_window for x in (ym[0], ym[1])]
    return conn.execute(
        f"""
        SELECT * FROM bank_deposits
        WHERE entity = ?
          AND is_noise = 0
          AND (
            COALESCE(NULLIF(txn_year, 0), statement_year),
            txn_month
          ) IN ({ph})
        ORDER BY txn_date ASC
        """,
        [project_co] + params,
    ).fetchall()

def _is_deposit_linked(conn, deposit_id):
    return bool(conn.execute(
        "SELECT 1 FROM deposit_invoice_links WHERE deposit_id = ?", (deposit_id,)
    ).fetchone())

def _reclaimable_for_group(conn, deposit_id, group_ids):
    """Can a consolidated match take this deposit? Returns displaced invoice ids, or None.

    Phase 1B runs first and claims a deposit for whichever single invoice came
    closest, even when the "best" candidate is off by thousands. That link then
    hid the deposit from Phase 2 forever, so an exact 1-deposit-covers-N-invoices
    payment could never be found once a partial had grabbed it.

    A partial is a fuzzy best guess; an exact-sum consolidated match is stronger
    evidence, so Phase 2 may displace it — but only when every invoice already
    linked to the deposit is (a) inside the group now being considered and
    (b) still no firmer than 'partial'. That keeps the reclaim from silently
    un-matching an invoice outside the group. Anything firmer
    ('matched'/'consolidated'/'split'/'manual') stays untouched.

    Returns [] when the deposit is unlinked (free to use).
    """
    rows = conn.execute(
        "SELECT invoice_id FROM deposit_invoice_links WHERE deposit_id = ?",
        (deposit_id,),
    ).fetchall()
    displaced = []
    for r in rows:
        inv_id = r["invoice_id"]
        if inv_id not in group_ids:
            return None
        if _current_status(conn, inv_id) != "partial":
            return None
        displaced.append(inv_id)
    return displaced

def _upsert_match(conn, invoice_id, deposit_id, status, match_type,
                  confidence, delta, days, notes, now_iso):
    existing = conn.execute(
        "SELECT id, match_status FROM ar_matches WHERE invoice_id = ?", (invoice_id,)
    ).fetchone()
    if existing:
        if existing["match_status"] == "manual":
            return
        conn.execute("""
            UPDATE ar_matches SET
                deposit_id=?, match_status=?, match_type=?, match_confidence=?,
                amount_delta=?, days_to_payment=?, notes=?, matched_at=?
            WHERE invoice_id=?
        """, (deposit_id, status, match_type, confidence, delta, days,
              notes, now_iso, invoice_id))
    else:
        conn.execute("""
            INSERT INTO ar_matches
                (invoice_id, deposit_id, match_status, match_type, match_confidence,
                 amount_delta, days_to_payment, notes, matched_at)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (invoice_id, deposit_id, status, match_type, confidence,
              delta, days, notes, now_iso))

def _link(conn, deposit_id, invoice_id, allocation, match_type, now_iso):
    conn.execute("""
        INSERT INTO deposit_invoice_links
            (deposit_id, invoice_id, allocation_amount, match_type, linked_at)
        VALUES (?,?,?,?,?)
        ON CONFLICT (deposit_id, invoice_id) DO UPDATE SET
            allocation_amount = EXCLUDED.allocation_amount,
            match_type        = EXCLUDED.match_type,
            linked_at         = EXCLUDED.linked_at
    """, (deposit_id, invoice_id, allocation, match_type, now_iso))

def _current_status(conn, invoice_id):
    row = conn.execute(
        "SELECT match_status FROM ar_matches WHERE invoice_id = ?", (invoice_id,)
    ).fetchone()
    return row["match_status"] if row else None

# ---------------------------------------------------------------------------
# Phase 0 -- Noise detection and deduplication
# ---------------------------------------------------------------------------

def _deposit_source(pdf_path):
    """QBO rows are one source; each statement PDF is its own source."""
    p = pdf_path or ""
    return "qbo" if p.startswith("qbo://") else p


def _duplicate_ids_across_sources(rows):
    """ids to flag as duplicates among same-entity/date/amount deposit rows.

    Rows from one source are all kept. The primary source (QBO when present,
    else the source with the most rows) keeps every row; each other source
    contributes at most as many duplicates as the primary has rows, so a third
    genuine same-day payment is never swallowed by a source that only saw two.
    """
    by_source = {}
    for r in rows:
        by_source.setdefault(_deposit_source(r["pdf_path"]), []).append(r["id"])
    if len(by_source) < 2:
        return []
    primary = "qbo" if "qbo" in by_source else max(
        by_source, key=lambda k: (len(by_source[k]), -min(by_source[k])))
    n_primary = len(by_source[primary])
    dups = []
    for src, ids in by_source.items():
        if src != primary:
            dups.extend(sorted(ids)[:n_primary])
    return dups


def _phase0_noise_and_dedup(conn, target_llc):
    where = "WHERE is_noise = 0"
    params = []
    if target_llc:
        where += " AND entity = ?"
        params.append(target_llc)

    deposits = conn.execute(
        f"SELECT id, description, amount FROM bank_deposits {where}", params
    ).fetchall()

    noise_kw = 0
    for dep in deposits:
        desc   = (dep["description"] or "").upper()
        reason = None
        for kw in NOISE_KEYWORDS:
            if kw in desc:
                reason = f"noise keyword: {kw.title()}"
                break
        if reason is None and dep["amount"] is not None and dep["amount"] < 10.0:
            reason = f"amount too small (${dep['amount']:.2f})"
        if reason:
            conn.execute(
                "UPDATE bank_deposits SET is_noise=1, noise_reason=? WHERE id=?",
                (reason, dep["id"])
            )
            noise_kw += 1

    # A duplicate is the SAME deposit seen through two sources (the QBO feed and
    # a bank-statement PDF, or two overlapping statement PDFs). Two genuine
    # deposits of the same amount on the same day inside ONE source are two
    # payments -- ROUND-ing and GROUP BY used to flag the second as a
    # "duplicate" and silently drop real cash.
    dupe_groups = conn.execute(f"""
        SELECT entity, txn_date, ROUND(CAST(amount AS numeric), 2) AS amt, COUNT(*) AS cnt
        FROM bank_deposits
        {where}
        GROUP BY entity, txn_date, ROUND(CAST(amount AS numeric), 2)
        HAVING COUNT(*) > 1
    """, params).fetchall()

    noise_dup = 0
    for grp in dupe_groups:
        rows = conn.execute("""
            SELECT id, pdf_path FROM bank_deposits
            WHERE entity = ? AND txn_date = ? AND ROUND(CAST(amount AS numeric), 2) = ? AND is_noise = 0
            ORDER BY id ASC
        """, (grp["entity"], grp["txn_date"], grp["amt"])).fetchall()
        for dup_id in _duplicate_ids_across_sources(rows):
            conn.execute(
                "UPDATE bank_deposits SET is_noise=1, noise_reason=? WHERE id=?",
                ("duplicate: same entity/date/amount from another source", dup_id)
            )
            noise_dup += 1

    conn.commit()
    print(f"  Phase 0: {noise_kw} noise entries, {noise_dup} duplicates flagged")
    return noise_kw, noise_dup

# ---------------------------------------------------------------------------
# Phase 1 -- Individual matching (1 deposit =~ 1 invoice)
# ---------------------------------------------------------------------------

def _phase1_individual(cfg, conn, invoices, now_iso):
    """
    Two-pass Phase 1:
      Pass A — exact matches only (within tolerance_pct).  Commits every
               confirmed match before moving on, so no deposit is claimed
               as a "partial" when a better exact match exists for an
               earlier-month invoice.
      Pass B — partial matches for invoices still unmatched after Pass A.

    Invoices are sorted chronologically (year, month) so earlier invoices
    always have first priority when two invoices compete for the same deposit.
    """
    tolerance_pct = cfg["match_settings"]["amount_tolerance_pct"]
    window_months  = cfg["match_settings"]["payment_window_months"]

    # Chronological order ensures earlier invoices get priority
    sorted_invoices = sorted(invoices, key=lambda i: (i["invoice_year"], i["invoice_month"]))

    matched = partial = unmatched = 0
    used_deposits = set()   # claimed this run (supplement to DB link table)

    def _find_best(inv, pass_statuses):
        """Return (best_dep, best_conf, best_status, best_delta) or (None,...)."""
        amount = inv["total_amount"]
        search_window = month_range(inv["invoice_year"], inv["invoice_month"], window_months)
        candidates    = _get_deposits_for_window(conn, inv["project_co"], search_window)

        best_dep = None; best_conf = -1.0
        best_status = "unmatched"; best_delta = None

        for dep in candidates:
            if dep["id"] in used_deposits:
                continue
            if _is_deposit_linked(conn, dep["id"]):
                continue
            conf, status = score_amount(amount, dep["amount"], tolerance_pct)
            if status not in pass_statuses:
                continue
            if conf > best_conf:
                best_conf = conf; best_status = status
                best_dep  = dep;  best_delta  = dep["amount"] - amount

        return best_dep, best_conf, best_status, best_delta

    # ── Pass A: exact matches only ────────────────────────────────────────
    print(f"  Phase 1A — exact matches ({len(sorted_invoices)} invoices)...")
    remaining = []
    for inv in sorted_invoices:
        inv_id = inv["id"]
        amount = inv["total_amount"]
        label  = f"{inv['invoice_month']:02d}/{inv['invoice_year']}"

        if amount is None:
            _upsert_match(conn, inv_id, None, "unmatched", "individual",
                          0.0, None, None, "Invoice amount not parsed", now_iso)
            unmatched += 1
            conn.commit()
            continue

        best_dep, best_conf, best_status, best_delta = _find_best(inv, {"matched"})

        if best_dep:
            dep_id = best_dep["id"]
            days   = days_to_pay(inv["invoice_year"], inv["invoice_month"], best_dep["txn_date"])
            _upsert_match(conn, inv_id, dep_id, "matched", "individual",
                          best_conf, best_delta, days, None, now_iso)
            _link(conn, dep_id, inv_id, amount, "individual", now_iso)
            used_deposits.add(dep_id)
            day_s = f"  +{days}d" if days is not None else ""
            print(f"    ok [{inv['project_co']}] {label} -> ${best_dep['amount']:,.2f}"
                  f"  delta ${best_delta:+,.2f}{day_s}")
            matched += 1
            conn.commit()
        else:
            remaining.append(inv)

    # ── Pass B: partial matches for still-unmatched invoices ─────────────
    print(f"  Phase 1B — partial matches ({len(remaining)} invoices remaining)...")
    for inv in remaining:
        inv_id = inv["id"]
        amount = inv["total_amount"]
        label  = f"{inv['invoice_month']:02d}/{inv['invoice_year']}"

        search_window = month_range(inv["invoice_year"], inv["invoice_month"], window_months)
        candidates    = _get_deposits_for_window(conn, inv["project_co"], search_window)

        best_dep, best_conf, best_status, best_delta = _find_best(inv, {"matched", "partial"})

        if best_dep and best_status == "partial":
            dep_id = best_dep["id"]
            days   = days_to_pay(inv["invoice_year"], inv["invoice_month"], best_dep["txn_date"])
            # A partial is a guess, not a payment: it writes ar_matches ONLY.
            # Linking it took the deposit out of circulation, so when the
            # customer later paid the real (September) invoice exactly, that
            # deposit was already "linked" to August at 5% off and September
            # went unmatched forever. It is re-evaluated every run instead.
            _upsert_match(conn, inv_id, dep_id, "partial", "individual",
                          best_conf, best_delta, days, None, now_iso)
            used_deposits.add(dep_id)   # this run only: one deposit, one guess
            delta_s = f"  delta ${best_delta:+,.2f}"
            day_s   = f"  +{days}d" if days is not None else ""
            print(f"    ~  [{inv['project_co']}] {label} -> ${best_dep['amount']:,.2f}"
                  f"{delta_s}{day_s}")
            partial += 1
        else:
            _upsert_match(conn, inv_id, None, "unmatched", "individual",
                          0.0, None, None,
                          f"No deposit in {len(search_window)}-month window "
                          f"({len(candidates)} candidates)", now_iso)
            # Include amount + invoice id: an LLC can have several invoices in the
            # same period, so project_co + MM/YYYY alone does not identify the row.
            print(f"    x  [{inv['project_co']}] {label} ${amount:,.2f} (inv #{inv_id})"
                  f" -> UNMATCHED ({len(candidates)} candidates)")
            unmatched += 1

        conn.commit()

    return matched, partial, unmatched

# ---------------------------------------------------------------------------
# Phase 2 -- Consolidated matching (1 deposit -> N consecutive invoices)
# ---------------------------------------------------------------------------

def _phase2_consolidated(cfg, conn, target_llc, scan_years, now_iso):
    tolerance_pct = cfg["match_settings"]["amount_tolerance_pct"]
    window_months  = cfg["match_settings"]["payment_window_months"]
    MAX_GROUP = 4

    years_ph   = ",".join("?" * len(scan_years))
    llc_clause = "AND i.project_co = ?" if target_llc else ""
    llc_params = [target_llc] if target_llc else []

    unmatched_invs = conn.execute(f"""
        SELECT i.* FROM ppa_invoices i
        JOIN ar_matches m ON m.invoice_id = i.id
        WHERE m.match_status IN ('unmatched', 'partial')
          AND i.invoice_year IN ({years_ph})
          AND i.total_amount IS NOT NULL
          {llc_clause}
        ORDER BY i.project_co, i.invoice_year, i.invoice_month
    """, list(scan_years) + llc_params).fetchall()

    by_llc = {}
    for inv in unmatched_invs:
        by_llc.setdefault(inv["project_co"], []).append(inv)

    total_matched = 0

    for llc, invs in by_llc.items():
        for start_idx in range(len(invs)):
            for group_size in range(2, MAX_GROUP + 1):
                end_idx = start_idx + group_size
                if end_idx > len(invs):
                    break

                group = invs[start_idx:end_idx]

                if not all(
                    _current_status(conn, inv["id"]) in ("unmatched", "partial")
                    for inv in group
                ):
                    continue

                consecutive = True
                for i in range(1, len(group)):
                    prev = group[i - 1]
                    curr = group[i]
                    exp_m = prev["invoice_month"] % 12 + 1
                    exp_y = prev["invoice_year"] + (1 if prev["invoice_month"] == 12 else 0)
                    if curr["invoice_month"] != exp_m or curr["invoice_year"] != exp_y:
                        consecutive = False
                        break
                if not consecutive:
                    continue

                if any(inv["total_amount"] is None for inv in group):
                    continue

                group_total = sum(inv["total_amount"] for inv in group)

                first = group[0]
                expanded = window_months + group_size
                search_window = month_range(
                    first["invoice_year"], first["invoice_month"], expanded
                )
                candidates = _get_deposits_for_window(conn, llc, search_window)

                group_ids = {inv["id"] for inv in group}

                for dep in candidates:
                    displaced = _reclaimable_for_group(conn, dep["id"], group_ids)
                    if displaced is None:
                        continue
                    conf, status = score_amount(group_total, dep["amount"], tolerance_pct)
                    if status != "matched":
                        continue

                    dep_id = dep["id"]
                    delta  = dep["amount"] - group_total
                    months_label = ", ".join(
                        f"{inv['invoice_month']:02d}/{inv['invoice_year']}"
                        for inv in group
                    )
                    print(f"  [{llc}] CONSOLIDATED: ${dep['amount']:,.2f} -> "
                          f"{group_size} invoices [{months_label}]  "
                          f"total=${group_total:,.2f}")
                    if displaced:
                        # _link upserts on (deposit_id, invoice_id) and every
                        # displaced invoice is in the group, so the stale partial
                        # links are rewritten as 'consolidated' below.
                        print(f"       (upgraded from partial match on invoice(s) "
                              f"{', '.join('#' + str(i) for i in displaced)})")

                    for inv in group:
                        days = days_to_pay(
                            inv["invoice_year"], inv["invoice_month"], dep["txn_date"]
                        )
                        _upsert_match(conn, inv["id"], dep_id,
                                      "consolidated", "consolidated",
                                      conf, delta, days,
                                      f"1 deposit covers {group_size} invoices "
                                      f"(total ${group_total:,.2f})", now_iso)
                        _link(conn, dep_id, inv["id"], inv["total_amount"],
                              "consolidated", now_iso)

                    conn.commit()
                    total_matched += group_size
                    break

    return total_matched

# ---------------------------------------------------------------------------
# Phase 3 -- Split matching (N deposits -> 1 invoice)
# ---------------------------------------------------------------------------

def _phase3_split(cfg, conn, target_llc, scan_years, now_iso):
    tolerance_pct = cfg["match_settings"]["amount_tolerance_pct"]
    window_months  = cfg["match_settings"]["payment_window_months"]

    years_ph   = ",".join("?" * len(scan_years))
    llc_clause = "AND i.project_co = ?" if target_llc else ""
    llc_params = [target_llc] if target_llc else []

    still_unmatched = conn.execute(f"""
        SELECT i.* FROM ppa_invoices i
        JOIN ar_matches m ON m.invoice_id = i.id
        WHERE m.match_status IN ('unmatched', 'partial')
          AND i.invoice_year IN ({years_ph})
          AND i.total_amount IS NOT NULL
          {llc_clause}
        ORDER BY i.project_co, i.invoice_year, i.invoice_month
    """, list(scan_years) + llc_params).fetchall()

    total_matched = 0

    for inv in still_unmatched:
        if _current_status(conn, inv["id"]) not in ("unmatched", "partial"):
            continue

        inv_id = inv["id"]
        llc    = inv["project_co"]
        amount = inv["total_amount"]
        month  = inv["invoice_month"]
        year   = inv["invoice_year"]
        label  = f"{month:02d}/{year}"

        search_window = month_range(year, month, window_months)
        candidates    = _get_deposits_for_window(conn, llc, search_window)

        free_deps = [
            dep for dep in candidates
            if not _is_deposit_linked(conn, dep["id"])
        ][:MAX_SPLIT_DEPOSITS]

        found = False
        for group_size in range(2, MAX_SPLIT_GROUP + 1):
            if found:
                break
            for combo in combinations(free_deps, group_size):
                combo_sum = sum(d["amount"] for d in combo)
                conf, status = score_amount(amount, combo_sum, tolerance_pct)
                if status != "matched":
                    continue

                primary = sorted(combo, key=lambda d: d["txn_date"] or "")[0]
                delta   = combo_sum - amount
                days    = days_to_pay(year, month, primary["txn_date"])

                _upsert_match(conn, inv_id, primary["id"],
                              "split", "split", conf, delta, days,
                              f"{group_size} deposits total ${combo_sum:,.2f}", now_iso)
                for dep in combo:
                    _link(conn, dep["id"], inv_id, dep["amount"], "split", now_iso)

                conn.commit()
                dep_str = " + ".join(f"${d['amount']:,.2f}" for d in combo)
                print(f"  [{llc}] {label} -- SPLIT: {dep_str} = ${combo_sum:,.2f} "
                      f"(invoice ${amount:,.2f})")
                total_matched += 1
                found = True
                break

    return total_matched

# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

def match_invoices(cfg, conn, args):
    scan_years = set(args.year) if args.year else set(cfg["scan_years"])
    target_llc = args.llc
    now_iso    = datetime.now(timezone.utc).isoformat()

    years_ph   = ",".join("?" * len(scan_years))
    llc_clause = "AND i.project_co = ?" if target_llc else ""
    llc_params = [target_llc] if target_llc else []

    if args.rematch:
        reset_ids = [
            r["id"] for r in conn.execute(f"""
                SELECT i.id FROM ppa_invoices i
                JOIN ar_matches m ON m.invoice_id = i.id
                WHERE m.match_status != 'manual'
                  AND i.invoice_year IN ({years_ph})
                  {llc_clause}
            """, list(scan_years) + llc_params).fetchall()
        ]
        if reset_ids:
            ph = ",".join("?" * len(reset_ids))
            conn.execute(
                f"DELETE FROM deposit_invoice_links WHERE invoice_id IN ({ph})",
                reset_ids
            )
            conn.execute(
                f"DELETE FROM ar_matches WHERE invoice_id IN ({ph}) "
                f"AND match_status != 'manual'",
                reset_ids
            )
        noise_reset = "UPDATE bank_deposits SET is_noise=0, noise_reason=NULL WHERE is_noise=1"
        if target_llc:
            conn.execute(noise_reset + " AND entity=?", (target_llc,))
        else:
            conn.execute(noise_reset)
        conn.commit()
        print("  Cleared existing matches for re-matching\n")

    all_invoices = conn.execute(f"""
        SELECT i.* FROM ppa_invoices i
        WHERE i.invoice_year IN ({years_ph})
        {llc_clause}
        ORDER BY i.invoice_year, i.invoice_month, i.project_co
    """, list(scan_years) + llc_params).fetchall()

    # Partials written by older runs hold a deposit_invoice_links row that
    # takes the deposit out of circulation; a partial is a guess and must not.
    conn.execute(f"""
        DELETE FROM deposit_invoice_links
        WHERE invoice_id IN (
            SELECT m.invoice_id FROM ar_matches m
            JOIN ppa_invoices i ON i.id = m.invoice_id
            WHERE m.match_status = 'partial'
              AND i.invoice_year IN ({years_ph})
              {llc_clause}
        )
    """, list(scan_years) + llc_params)
    conn.commit()

    to_match = []
    for inv in all_invoices:
        status = _current_status(conn, inv["id"])
        # 'partial' is re-evaluated every run: a better (exact) deposit may
        # have arrived, or the guess's deposit may now belong to another invoice.
        if status is None or status in ("unmatched", "partial"):
            to_match.append(inv)

    print("Phase 0 -- Marking noise deposits...")
    _phase0_noise_and_dedup(conn, target_llc)

    print(f"\nPhase 1 -- Individual matching ({len(to_match)} invoices to process)...")
    m1, p1, u1 = _phase1_individual(cfg, conn, to_match, now_iso)

    print("\nPhase 2 -- Consolidated matching (1 deposit -> N invoices)...")
    m2 = _phase2_consolidated(cfg, conn, target_llc, scan_years, now_iso)
    if m2 == 0:
        print("  (no consolidated matches found)")

    print("\nPhase 3 -- Split matching (N deposits -> 1 invoice)...")
    m3 = _phase3_split(cfg, conn, target_llc, scan_years, now_iso)
    if m3 == 0:
        print("  (no split matches found)")

    final = conn.execute(f"""
        SELECT m.match_status, COUNT(*) AS n
        FROM ar_matches m
        JOIN ppa_invoices i ON i.id = m.invoice_id
        WHERE i.invoice_year IN ({years_ph})
        {llc_clause}
        GROUP BY m.match_status
    """, list(scan_years) + llc_params).fetchall()

    counts = {r["match_status"]: r["n"] for r in final}
    total  = sum(counts.values())

    print(f"\n{'='*55}")
    print(f"  Match complete -- {total} invoices total")
    print(f"  ok  Matched:      {counts.get('matched', 0)}")
    if counts.get("consolidated", 0):
        print(f"  +   Consolidated: {counts.get('consolidated', 0)}")
    if counts.get("split", 0):
        print(f"  /   Split:        {counts.get('split', 0)}")
    print(f"  ~   Partial:      {counts.get('partial', 0)}")
    print(f"  x   Unmatched:    {counts.get('unmatched', 0)}")
    if counts.get("manual", 0):
        print(f"  M   Manual:       {counts.get('manual', 0)}")
    print(f"{'='*55}")

    good = (counts.get("matched", 0) + counts.get("consolidated", 0)
            + counts.get("split", 0))
    return good, counts.get("partial", 0), counts.get("unmatched", 0)

# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Match PPA invoices to bank deposits")
    parser.add_argument("--year",    type=int, nargs="+",
                        help="Limit to specific year(s)")
    parser.add_argument("--llc",     type=str,
                        help="Limit to a single LLC (exact name)")
    parser.add_argument("--rematch", action="store_true",
                        help="Clear and redo all matches (preserves manual overrides)")
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    sys.path.insert(0, str(SCRIPT_DIR))
    from db_init import get_db
    db_path = PROJECT_DIR / cfg["db_path"]
    conn = get_db(str(db_path))

    print(f"Database: {db_path}")
    print(f"Years:    {args.year or cfg['scan_years']}")
    if args.llc:
        print(f"LLC:      {args.llc}")
    print()

    match_invoices(cfg, conn, args)
    conn.close()

if __name__ == "__main__":
    main()
