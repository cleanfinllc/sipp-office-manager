#!/usr/bin/env python3
"""D2 Curtailment Tracker — detect unexplained generation loss from daily KPI
data and record it for O&M triage.

DETECTION IS NOT ATTRIBUTION. The screen below is a yield gap: any day where
actual < expected in performance_kpi_daily. It cannot tell *why* production was
lost. In this portfolio the gaps are overwhelmingly inverter downtime — an
owner-side loss — not an offtaker- or grid-caused curtailment.

Consequence: this agent records events ONLY. It deliberately does not write
`billing_adjustments`. Deemed generation is billable to an offtaker only when
the reduction is attributable to the offtaker or the grid, and a yield-gap
screen cannot establish that. Nothing this agent writes reaches a PPA invoice.
`deemed_revenue_usd` is the valuation of the lost energy for O&M
prioritisation, not an invoice line. The attribution logic that would have to
come first lives in core/monitoring/correlation.py::classify_site_drop.

Idempotence: inserts are ON CONFLICT ... DO UPDATE against
uq_curtailment_site_ts_source, so overlapping windows and re-runs cannot
double-count AND a re-computed KPI row refreshes the event it already produced
(the source upserts, so DO NOTHING left every event frozen at its first
value). An event whose KPI row no longer shows a gap -- the row was recomputed,
or went NULL because reporting capacity fell below registry capacity -- is
RETRACTED, inside the scanned window only. That wide-lookback re-scan is
required: performance_kpi_daily is backfilled late, so a narrow trailing window
permanently misses rows that arrive after it has passed.

DEADBAND: a day is a candidate only when the gap is both >= ``min_gap_pct`` of
expected and >= ``min_gap_kwh``. Expected is a monthly baseline prorated flat
across the days, so roughly half of all site-days read below it by weather
alone; without a deadband that is half the portfolio "curtailed" every day.
Defaults 15 % / 50 kWh, overridable under ``curtailment`` in office-config.
"""
import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from db.connection import get_connection

# A monthly run must re-scan the whole previous month: on the 5th, a 31-day
# month needs 35 days just to reach its 1st, so 35 leaves no slack for a run
# that slips a day. 45 covers the month, the slip, and KPI rows that land well
# after their report_date. Safe only because inserts dedupe.
DEFAULT_LOOKBACK_DAYS = 45

# Screen deadband (hardening plan Q3). Both must be exceeded.
DEFAULT_MIN_GAP_PCT = 15.0
DEFAULT_MIN_GAP_KWH = 50.0


def load_deadband() -> tuple[float, float]:
    """``(min_gap_pct, min_gap_kwh)`` from office-config ``curtailment``.

    Read through the config resolver (never ``config/`` directly -- tenant data
    lives in ``config/local/``); a missing key falls back to the defaults.
    """
    try:
        from core.config_loader import get_config
        cfg = (get_config("office-config") or {}).get("curtailment") or {}
    except Exception:
        cfg = {}
    return (float(cfg.get("min_gap_pct", DEFAULT_MIN_GAP_PCT)),
            float(cfg.get("min_gap_kwh", DEFAULT_MIN_GAP_KWH)))


def passes_deadband(gap_kwh, expected_kwh, min_pct: float, min_kwh: float) -> bool:
    """True when a negative yield gap is big enough to be worth recording.

    NULL gap or NULL/zero expected is UNKNOWN, never a candidate.
    """
    if gap_kwh is None or not expected_kwh or expected_kwh <= 0:
        return False
    lost = -float(gap_kwh)
    if lost <= 0:
        return False
    return lost >= min_kwh and (lost / float(expected_kwh) * 100.0) >= min_pct


RETRACTED_CAUSE = "retracted"


def stale_event_ids(existing: list[dict], candidate_keys: set) -> list[int]:
    """Event ids whose (site_id, date) is no longer a candidate in the window.

    A row already retracted is not stale again — it is left as it is.
    """
    return [e["event_id"] for e in existing
            if (e["site_id"], str(e["d"])) not in candidate_keys
            and e.get("cause") != RETRACTED_CAUSE]


def detect_curtailment(site_id: int, lookback_days: int = DEFAULT_LOOKBACK_DAYS,
                       month: str | None = None) -> list[dict]:
    """
    Detect generation-loss events by comparing actual production to expected
    baseline. Uses performance_kpi_daily where yield_gap_kwh < 0.

    If `month` (YYYY-MM) is given, the window is that whole calendar month;
    otherwise it's the last `lookback_days` days ending today.
    """
    if month:
        year, mon = (int(p) for p in month.split("-"))
        start = date(year, mon, 1)
        end = date(year + 1, 1, 1) if mon == 12 else date(year, mon + 1, 1)
        with get_connection("om") as conn:
            rows = conn.execute(
                """SELECT site_id, report_date, actual_kwh, expected_kwh,
                          yield_gap_kwh, yield_gap_usd
                   FROM performance_kpi_daily
                   WHERE site_id = ? AND report_date >= ? AND report_date < ?
                     AND yield_gap_kwh < 0
                   ORDER BY report_date""",
                (site_id, start.isoformat(), end.isoformat())
            ).fetchall()
    else:
        cutoff = (date.today() - timedelta(days=lookback_days)).isoformat()
        with get_connection("om") as conn:
            rows = conn.execute(
                """SELECT site_id, report_date, actual_kwh, expected_kwh,
                          yield_gap_kwh, yield_gap_usd
                   FROM performance_kpi_daily
                   WHERE site_id = ? AND report_date >= ? AND yield_gap_kwh < 0
                   ORDER BY report_date""",
                (site_id, cutoff)
            ).fetchall()

    min_pct, min_kwh = load_deadband()
    events = []
    for r in rows:  # RealDictRow — access by column name, never unpack
        gap = r["yield_gap_kwh"]
        if not passes_deadband(gap, r["expected_kwh"], min_pct, min_kwh):
            continue
        events.append({
            "site_id": r["site_id"],
            "report_date": str(r["report_date"]),
            "actual_kwh": r["actual_kwh"],
            "expected_kwh": r["expected_kwh"],
            "lost_kwh": abs(gap),
        })
    return events


def scan_window(month: str | None, lookback_days: int) -> tuple[str, str]:
    """``[start, end)`` ISO dates that :func:`detect_curtailment` scans."""
    if month:
        year, mon = (int(p) for p in month.split("-"))
        start = date(year, mon, 1)
        end = date(year + 1, 1, 1) if mon == 12 else date(year, mon + 1, 1)
        return start.isoformat(), end.isoformat()
    return ((date.today() - timedelta(days=lookback_days)).isoformat(),
            (date.today() + timedelta(days=1)).isoformat())


def compute_deemed_revenue(project_co: str, lost_kwh: float) -> float | None:
    """
    Value the lost energy using the portfolio-wide valuation rule.
    Uses core.portfolio.value_per_kwh() — THE single source for PPA and
    offset rates.  Returns None for offset entities without a set rate.

    This is a valuation for O&M prioritisation. It is NOT invoiced — see the
    module docstring.
    """
    from core.portfolio import value_per_kwh
    rate = value_per_kwh(project_co)
    if rate is None:
        return None
    return lost_kwh * rate


def main():
    parser = argparse.ArgumentParser(description="Curtailment Tracker (D2)")
    parser.add_argument("--site-id", type=int, help="Specific site_id to check")
    parser.add_argument("--lookback-days", type=int, default=DEFAULT_LOOKBACK_DAYS,
                        help=f"Days to look back (default {DEFAULT_LOOKBACK_DAYS})")
    parser.add_argument("--month", help="Month to check YYYY-MM (overrides lookback)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    window = f"month {args.month}" if args.month else f"last {args.lookback_days} days"
    print(f"=== Curtailment Tracker ({window}) ===")
    print("    record-only — no billing adjustments are created")

    # Get sites to check
    with get_connection("om") as conn:
        if args.site_id:
            rows = conn.execute(
                "SELECT site_id, project_co FROM site_registry WHERE site_id = ?",
                (args.site_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT site_id, project_co FROM site_registry"
            ).fetchall()
        sites = [(r["site_id"], r["project_co"]) for r in rows]

    if not sites:
        print("[INFO] No sites found — nothing to do")
        return

    # Read phase — gather every candidate before opening the write transaction.
    candidates = []
    for site_id, project_co in sites:
        for ev in detect_curtailment(site_id, args.lookback_days, month=args.month):
            ev["project_co"] = project_co
            ev["deemed_usd"] = compute_deemed_revenue(project_co, ev["lost_kwh"])
            candidates.append(ev)
    candidates.sort(key=lambda e: (e["report_date"], e["project_co"]))

    def fmt(ev):
        usd = ev["deemed_usd"]
        val = f"${usd:,.2f}" if usd is not None else "n/a (no rate)"
        return (f"{ev['report_date']}  {ev['project_co']:<38} "
                f"lost={ev['lost_kwh']:>9,.0f} kWh  value={val}")

    if args.dry_run:
        for ev in candidates:
            print(f"[DRY RUN] {fmt(ev)}")
        print(f"[DRY RUN] Would insert up to {len(candidates)} curtailment events "
              f"(existing ones dedupe on re-run)")
        print("=== Curtailment Tracker Complete ===")
        return

    inserted = 0
    refreshed = 0
    retracted = 0
    window_start, window_end = scan_window(args.month, args.lookback_days)
    scanned_sites = [sid for sid, _ in sites]
    # One transaction for the whole batch: a mid-loop failure leaves no partial
    # write behind.
    with get_connection("om") as conn:
        for ev in candidates:
            # Offset entities with no rate are still recorded — the lost energy
            # is real even when it has no dollar valuation. deemed_revenue_usd
            # is left NULL so "no rate" stays distinguishable from "$0".
            cur = conn.execute(
                """INSERT INTO curtailment_events
                   (project_co, site_id, start_ts, cause, lost_kwh,
                    deemed_revenue_usd, source)
                   VALUES (?, ?, ?, 'yield_gap_detection', ?, ?,
                           'performance_kpi_daily')
                   ON CONFLICT (site_id, start_ts, source) DO UPDATE SET
                     cause = EXCLUDED.cause,
                     lost_kwh = EXCLUDED.lost_kwh,
                     deemed_revenue_usd = EXCLUDED.deemed_revenue_usd
                   RETURNING (xmax = 0) AS inserted""",
                (ev["project_co"], ev["site_id"], ev["report_date"],
                 ev["lost_kwh"], ev["deemed_usd"])
            )
            row = cur.fetchone()
            if row and row["inserted"]:
                inserted += 1
                print(f"[NEW]  {fmt(ev)}")
            else:
                refreshed += 1

        # Retract: events this detector wrote for a day inside the scanned
        # window that no longer shows a gap. The row is KEPT (cause='retracted',
        # amounts zeroed) — an event is a ledger row, and a changed deadband
        # must not erase history. The table has no notes column, so the prior
        # values are printed here; the upsert above restores cause if the gap
        # comes back.
        keys = {(e["site_id"], e["report_date"]) for e in candidates}
        existing = conn.execute(
            """SELECT event_id, site_id, start_ts::date AS d, cause,
                      lost_kwh, deemed_revenue_usd
               FROM curtailment_events
               WHERE source = 'performance_kpi_daily'
                 AND start_ts >= ? AND start_ts < ?
                 AND site_id = ANY(?)""",
            (window_start, window_end, scanned_sites)
        ).fetchall()
        prior = {e["event_id"]: e for e in existing}
        for event_id in stale_event_ids(existing, keys):
            conn.execute(
                """UPDATE curtailment_events
                   SET cause = ?, lost_kwh = 0, deemed_revenue_usd = 0
                   WHERE event_id = ?""",
                (RETRACTED_CAUSE, event_id))
            e = prior[event_id]
            print(f"[RETRACTED] event {event_id} site {e['site_id']} {e['d']} "
                  f"(was lost_kwh={e.get('lost_kwh')}, "
                  f"deemed_revenue_usd={e.get('deemed_revenue_usd')})")
            retracted += 1

    print(f"[OK] {len(candidates)} candidate(s) in window — "
          f"{inserted} new event(s), {refreshed} refreshed, "
          f"{retracted} retracted (KPI no longer shows a gap)")
    print("     No billing adjustments created (loss is owner-side, not "
          "offtaker-caused).")
    print("=== Curtailment Tracker Complete ===")


if __name__ == "__main__":
    main()
