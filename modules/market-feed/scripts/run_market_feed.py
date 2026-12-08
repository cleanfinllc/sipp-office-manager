#!/usr/bin/env python3
"""Market Feed — daily CAISO day-ahead LMP averages per node.

Fetches real day-ahead prices from the CAISO OASIS public API and stores one
row per node per day in om.market_price_daily. Intended for PPA price
benchmarking; nothing consumes it operationally yet.

OASIS is free and unauthenticated — there is no account, key, or credential.
An earlier version gated the fetch on OASIS_USERNAME/OASIS_PASSWORD, which do
not exist, so every run fell through to a hardcoded $35.00/MWh constant and
reported success. Do not reintroduce a credential check.

Two averages are stored. A flat 24-hour mean is the wrong benchmark for a solar
PPA — CAISO prices peak after sundown and trough at midday under solar
saturation — so the solar-window mean (HE8–18) is kept alongside it. Over
2026-07-26..08-01 at DLAP_PGAE-APND the flat mean ran 20–28% above the solar
mean. Benchmarking against the flat number makes a fair PPA look underpriced.

Only the daily aggregate is persisted; the hourly rows are fetched, averaged in
memory and discarded by design.

Operational notes:
  - OASIS throttles hard. Two back-to-back requests return HTTP 429, so calls
    are spaced and retried with backoff.
  - One request can span multiple days, so each run re-fetches a trailing
    window. A missed run heals itself on the next one; settled day-ahead prices
    never change, so re-fetching is free and the upsert makes it idempotent.
  - Range queries are capped at ~31 days, so backfills are chunked.

Usage:
    python run_market_feed.py                      # trailing window + tomorrow
    python run_market_feed.py --dry-run
    python run_market_feed.py --start 2026-01-01   # backfill from a date
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from core.config_loader import config_path          # noqa: E402
from db.connection import get_connection            # noqa: E402

logger = logging.getLogger("market_feed")

OASIS_URL = "https://oasis.caiso.com/oasisapi/SingleZip"

# Hours ending 8–18 — the window a fixed-tilt PV array actually generates in.
SOLAR_HOUR_START, SOLAR_HOUR_END = 8, 18

# OASIS returns 429 on rapid successive calls. Measured: two back-to-back
# requests are throttled; 5s apart is reliably accepted.
REQUEST_SPACING_SEC = 6.0
MAX_RETRIES = 4

# A range query is capped near 31 days and returns a zipped XML error document
# (no CSV) when exceeded. Chunks overlap by a day, so the request span is
# MAX_RANGE_DAYS + 1 — keep that under the cap.
MAX_RANGE_DAYS = 28

# Default trailing window. Wide enough that a few missed runs self-heal, and
# free because it is the same single request.
DEFAULT_LOOKBACK_DAYS = 7


PACIFIC = ZoneInfo("America/Los_Angeles")


def pacific_midnight_gmt(d: date) -> str:
    """OASIS GMT timestamp of local (Pacific) midnight starting day ``d``.

    07:00Z during daylight time but 08:00Z in winter. The window was a fixed
    ``T07:00-0000``: in winter that is 23:00 the PREVIOUS evening, so the
    request ended one hour short of the last operating day -- it came back with
    23 of 24 hours and the ``>= 23`` completeness filter accepted it as whole.
    """
    local = datetime(d.year, d.month, d.day, tzinfo=PACIFIC)
    return local.astimezone(timezone.utc).strftime("%Y%m%dT%H:%M-0000")


def expected_hours(d: date) -> int:
    """Hours in the Pacific operating day: 23 (spring forward), 24 or 25."""
    start = datetime(d.year, d.month, d.day, tzinfo=PACIFIC)
    nxt = d + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=PACIFIC)
    return round((end.astimezone(timezone.utc) - start.astimezone(timezone.utc))
                 .total_seconds() / 3600)


def complete_days(node_days: dict[str, dict], begin: date, end: date) -> dict[str, dict]:
    """Keep only days that hold every hour the operating day has.

    Not a flat ``>= 23``: that accepts a winter day missing its last hour. A
    day must carry ``expected_hours`` (23 on the spring-forward day, 25 on the
    fall-back day), and fall inside ``[begin, end)``.
    """
    out = {}
    for d, agg in node_days.items():
        try:
            day = date.fromisoformat(d)
        except ValueError:
            continue
        if not (begin <= day < end):
            continue
        if agg["hours_counted"] >= expected_hours(day):
            out[d] = agg
    return out


def load_market_config() -> dict:
    """Load market.json through the resolver.

    Never open ROOT/"config"/market.json directly: real tenant config lives in
    config/local/ and the tracked copy holds only placeholders, so a direct read
    silently returns empty node lists with no error.
    """
    path = config_path("market.json")
    if not path.exists():
        return {}
    with open(path) as f:
        return json.load(f)


def _fetch_zip(params: dict) -> bytes:
    """GET the OASIS SingleZip endpoint with backoff on throttling."""
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    url = f"{OASIS_URL}?{qs}"
    delay = REQUEST_SPACING_SEC
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(url, timeout=90) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                logger.warning("OASIS throttled (429), attempt %d/%d — waiting %.0fs",
                               attempt, MAX_RETRIES, delay)
                time.sleep(delay)
                delay *= 2
                continue
            raise
        except urllib.error.URLError as e:
            last_err = e
            logger.warning("OASIS request failed (%s), attempt %d/%d", e, attempt, MAX_RETRIES)
            time.sleep(delay)
            delay *= 2
    raise RuntimeError(f"OASIS request failed after {MAX_RETRIES} attempts: {last_err}")


def fetch_dam_hourly(node: str, start: date, end: date) -> dict[str, dict[int, float]]:
    """Fetch day-ahead LMP for a node over [start, end).

    Returns {price_date: {hour: lmp_usd_per_mwh}}. Only LMP_TYPE=LMP is kept —
    the response also carries the MCC/MCE/MCL/MGHG components.
    """
    raw = _fetch_zip({
        "queryname": "PRC_LMP",
        "startdatetime": pacific_midnight_gmt(start),
        "enddatetime": pacific_midnight_gmt(end),
        "version": "12",
        "market_run_id": "DAM",
        "node": node,
        "resultformat": "6",          # CSV
    })

    out: dict[str, dict[int, float]] = defaultdict(dict)
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".csv")]
        if not names:
            # OASIS returns a zipped XML error document (no CSV) for an invalid
            # query — most often a range over the ~31-day cap. Raise rather than
            # return {}: a silently empty chunk looks identical to "no data" and
            # cost 60 days of a backfill before this was caught.
            body = z.read(z.namelist()[0])[:400].decode("utf-8", "replace") if z.namelist() else ""
            raise RuntimeError(
                f"OASIS returned no CSV for {node} {start}..{end} — {body.strip()}")
        with z.open(names[0]) as fh:
            for row in csv.DictReader(io.TextIOWrapper(fh, "utf-8")):
                if row.get("LMP_TYPE") != "LMP":
                    continue
                try:
                    out[row["OPR_DT"]][int(row["OPR_HR"])] = float(row["MW"])
                except (KeyError, TypeError, ValueError):
                    continue
    return dict(out)


def aggregate_day(hours: dict[int, float]) -> dict | None:
    """Collapse a day of hourly LMP into the stored aggregates."""
    if not hours:
        return None
    vals = list(hours.values())
    solar = [v for h, v in hours.items() if SOLAR_HOUR_START <= h <= SOLAR_HOUR_END]
    return {
        "avg_lmp_flat": round(sum(vals) / len(vals), 4),
        "avg_lmp_solar": round(sum(solar) / len(solar), 4) if solar else None,
        "min_lmp": round(min(vals), 4),
        "max_lmp": round(max(vals), 4),
        "hours_counted": len(vals),
    }


def persist(node: str, days: dict[str, dict], dry_run: bool = False) -> int:
    """Upsert daily aggregates. Settled DAM prices are stable, so re-running an
    overlapping window updates in place rather than duplicating."""
    if dry_run or not days:
        return 0
    written = 0
    with get_connection("om") as conn:
        for price_date, agg in sorted(days.items()):
            conn.execute(
                """INSERT INTO market_price_daily
                   (node, price_date, market_run, avg_lmp_flat, avg_lmp_solar,
                    min_lmp, max_lmp, hours_counted, source)
                   VALUES (?, ?, 'DAM', ?, ?, ?, ?, ?, 'caiso_oasis')
                   ON CONFLICT (node, price_date, market_run) DO UPDATE SET
                     avg_lmp_flat  = EXCLUDED.avg_lmp_flat,
                     avg_lmp_solar = EXCLUDED.avg_lmp_solar,
                     min_lmp       = EXCLUDED.min_lmp,
                     max_lmp       = EXCLUDED.max_lmp,
                     hours_counted = EXCLUDED.hours_counted""",
                (node, price_date, agg["avg_lmp_flat"], agg["avg_lmp_solar"],
                 agg["min_lmp"], agg["max_lmp"], agg["hours_counted"]),
            )
            written += 1
    return written


def _chunks(start: date, end: date, size: int):
    """Split [start, end) into <= size-day spans, overlapping by one day.

    OASIS windows are GMT (T07:00-0000) while rows are stamped by operating day,
    so the final day of a span comes back with only a fraction of its hours.
    Overlapping by a day means every day is fully covered by some request;
    _merge_day then keeps whichever copy has more hours.
    """
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=size), end)
        # +1 day of overlap so nxt-1 is complete in the following request.
        yield cur, min(nxt + timedelta(days=1), end)
        cur = nxt


def _merge_day(store: dict[str, dict], price_date: str, agg: dict) -> None:
    """Keep the most complete version of a day seen across overlapping chunks."""
    prev = store.get(price_date)
    if prev is None or agg["hours_counted"] > prev["hours_counted"]:
        store[price_date] = agg


def main(dry_run: bool = False, start: date | None = None) -> dict:
    cfg = load_market_config()
    nodes = cfg.get("lmp_nodes") or []
    if not nodes:
        # Explicitly do nothing rather than invent a price. The previous
        # version's hardcoded fallback is exactly what this guard prevents.
        msg = ("No lmp_nodes configured in market.json — nothing to fetch. "
               "Add nodes to config/local/market.json (e.g. DLAP_PGAE-APND).")
        logger.warning(msg)
        return {"status": "not_configured", "message": msg,
                "nodes": 0, "days_written": 0}

    today = date.today()
    # Fetch through tomorrow: next-day DAM clears ~13:00 PT the day before, so
    # a morning run already has the forward day available.
    end = today + timedelta(days=2)
    begin = start or (today - timedelta(days=DEFAULT_LOOKBACK_DAYS))

    summary = {"status": "ok", "nodes": len(nodes), "market_run": "DAM",
               "window": f"{begin}..{end - timedelta(days=1)}",
               "dry_run": dry_run, "days_written": 0, "per_node": {}}

    first_request = True
    for node in nodes:
        node_days: dict[str, dict] = {}
        for c_start, c_end in _chunks(begin, end, MAX_RANGE_DAYS):
            if not first_request:
                time.sleep(REQUEST_SPACING_SEC)
            first_request = False
            try:
                hourly = fetch_dam_hourly(node, c_start, c_end)
            except Exception as exc:                       # noqa: BLE001
                logger.error("Fetch failed for %s %s..%s: %s", node, c_start, c_end, exc)
                summary["status"] = "partial"
                continue
            for price_date, hours in hourly.items():
                agg = aggregate_day(hours)
                if agg:
                    _merge_day(node_days, price_date, agg)

        # Drop incomplete days rather than storing a "daily average" over a
        # handful of hours. A day must hold every hour its Pacific operating
        # day has (23 / 24 / 25); anything less is a window artifact or a
        # genuinely partial publication.
        complete = complete_days(node_days, begin, end)
        dropped = len(node_days) - len(complete)
        if dropped:
            logger.info("%s: skipped %d incomplete/out-of-range day(s)", node, dropped)

        written = persist(node, complete, dry_run=dry_run)
        summary["per_node"][node] = {"days_fetched": len(complete),
                                     "days_skipped_incomplete": dropped,
                                     "days_written": written}
        summary["days_written"] += written
        logger.info("%s: %d day(s) fetched, %d written", node, len(node_days), written)

    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="CAISO daily LMP averages")
    ap.add_argument("--dry-run", action="store_true", help="Fetch but do not write")
    ap.add_argument("--start", help="Backfill start date YYYY-MM-DD")
    args = ap.parse_args()

    result = main(dry_run=args.dry_run,
                  start=date.fromisoformat(args.start) if args.start else None)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["status"] in ("ok", "not_configured") else 1)
