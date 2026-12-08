#!/usr/bin/env python3
"""load_wa_baseline.py — load PowerTrack weather-adjusted expected energy.

Feeds om.weather_adjusted_baseline, the monthly input to the
'meor_weather_adjusted' guarantee model (MEOR = WA-expected x GR).

Accepts CSV or Excel exported from PowerTrack (or any sheet) with one row per
site (or LLC) per month. Column names are matched loosely (case/space
insensitive):

  site / site name / llc / project_co / project        → entity
  year + month, or date / month (date-like)          → period
  expected / weather adjusted / wa_expected / model  → kWh value
                              (first matching numeric column wins)

Site names are resolved to LLCs via om.site_registry.ae_site_name and
om.inverter_registry.ae_site_name (exact, then case-insensitive substring).
Multiple sites per LLC are summed per month. Re-loading upserts.

Usage:
    python3 scripts/load_wa_baseline.py <file.csv|file.xlsx> [--sheet NAME] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def _parse_month_label(v) -> tuple[int, int] | None:
    """'Jan-22' / 'Jan-2022' / datetime -> (year, month)."""
    if isinstance(v, (datetime, date)):
        return v.year, v.month
    if not v:
        return None
    s = str(v).strip()
    for fmt in ("%b-%y", "%b-%Y", "%B-%y", "%B-%Y", "%Y-%m"):
        try:
            p = datetime.strptime(s, fmt)
            return p.year, p.month
        except ValueError:
            continue
    return None


def read_powertrack_stacked(rows: list[tuple]) -> list[dict]:
    """PowerTrack multi-site export: stacked per-site blocks where each block
    has a label row ('Estimated Production' | 'Expected Production' |
    'Cumulative Generation' | 'Generation' | 'Site ID' | 'Site name') and each
    data row carries month in col A plus Site ID/name in trailing columns.
    'Expected Production' is the PV-model (weather-adjusted) expected energy.
    """
    out = []
    col_map: dict[str, int] = {}
    for r in rows:
        labels = {_norm(v): i for i, v in enumerate(r) if isinstance(v, str)}
        if "expectedproduction" in labels and "sitename" in labels:
            col_map = {k: labels[k] for k in
                       ("expectedproduction", "estimatedproduction",
                        "generation", "sitename") if k in labels}
            continue
        if not r:
            continue
        period = _parse_month_label(r[0])
        if not period or not col_map:
            continue
        def cell(key):
            i = col_map.get(key)
            return r[i] if i is not None and i < len(r) else None
        site = cell("sitename")
        exp = cell("expectedproduction")
        if site is None or exp is None:
            continue
        out.append({"site": str(site), "year": period[0], "month": period[1],
                    "wa_expected_kwh": float(exp),
                    "actual_kwh": cell("generation")})
    return out


def read_rows(path: str, sheet: str | None) -> list[dict]:
    """Return list of {col_name: value} dicts from CSV or Excel."""
    if path.lower().endswith((".xlsx", ".xlsm", ".xls")):
        import openpyxl
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        ws = wb[sheet] if sheet else wb.active
        rows = list(ws.iter_rows(values_only=True))
        # PowerTrack stacked multi-site export?
        flat = [_norm(v) for r in rows[:40] for v in r if isinstance(v, str)]
        if "expectedproduction" in flat and "sitename" in flat:
            parsed = read_powertrack_stacked(rows)
            if parsed:
                print(f"detected PowerTrack stacked export: {len(parsed)} site-month rows")
                return parsed
        # generic: header = first row with >= 2 non-empty string cells
        h_i = next(i for i, r in enumerate(rows)
                   if sum(1 for v in r if isinstance(v, str) and v.strip()) >= 2)
        hdr = [str(v).strip() if v is not None else f"col{i}" for i, v in enumerate(rows[h_i])]
        return [dict(zip(hdr, r)) for r in rows[h_i + 1:] if any(v is not None for v in r)]
    import csv
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def pick(row: dict, *keys: str):
    """First value whose normalized column name contains any of *keys*."""
    for col, val in row.items():
        n = _norm(col)
        if any(k in n for k in keys):
            return val
    return None


def parse_period(row: dict) -> tuple[int, int] | None:
    y, m = pick(row, "year"), None
    for col, val in row.items():
        if _norm(col) == "month":
            m = val
    if y and m:
        try:
            mi = int(m)
        except (TypeError, ValueError):  # month name
            try:
                mi = datetime.strptime(str(m)[:3], "%b").month
            except ValueError:
                return None
        return int(y), mi
    d = pick(row, "date", "month", "period")
    if isinstance(d, (datetime, date)):
        return d.year, d.month
    if d:
        s = str(d).strip()
        for fmt in ("%Y-%m-%d", "%Y-%m", "%m/%d/%Y", "%b %Y", "%B %Y", "%b-%y", "%m/%Y"):
            try:
                p = datetime.strptime(s[:10] if "%d" in fmt else s, fmt)
                return p.year, p.month
            except ValueError:
                continue
    return None


def build_site_map() -> dict[str, str]:
    """normalized AE site name -> project_co (from registry tables).

    Each query gets its own connection so a missing column in one table
    can't poison the transaction for the next.
    """
    from db.connection import get_connection
    out: dict[str, str] = {}
    # AE site names live on inverter_registry; LLC comes via site_registry
    try:
        with get_connection("om") as conn:
            for r in conn.execute(
                    "SELECT DISTINCT i.ae_site_name, s.project_co "
                    "FROM inverter_registry i JOIN site_registry s USING (site_id) "
                    "WHERE i.ae_site_name IS NOT NULL").fetchall():
                out[_norm(r["ae_site_name"])] = r["project_co"]
    except Exception as e:
        print(f"  (inverter_registry mapping unavailable: {e})")
    with get_connection("om") as conn:
        for r in conn.execute("SELECT DISTINCT project_co FROM site_registry").fetchall():
            out[_norm(r["project_co"])] = r["project_co"]
    return out


def resolve_llc(name: str, site_map: dict[str, str]) -> str | None:
    n = _norm(name)
    if n in site_map:
        return site_map[n]
    for key, llc in site_map.items():
        if len(n) >= 8 and (n in key or key in n):
            return llc
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--sheet", default=None)
    ap.add_argument("--source", default="powertrack")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    from db.connection import get_connection

    rows = read_rows(args.file, args.sheet)
    print(f"read {len(rows)} rows from {os.path.basename(args.file)}")
    if not rows:
        sys.exit(1)
    print(f"columns: {list(rows[0].keys())}")

    site_map = build_site_map()

    agg: dict[tuple[str, int, int], float] = {}
    unresolved: set[str] = set()
    skipped = 0
    for row in rows:
        ent = pick(row, "sitename", "site", "llcname", "llc", "project", "entity", "name")
        period = parse_period(row)
        val = pick(row, "weatheradjusted", "waexpected", "expected", "model", "kwh")
        try:
            val = float(str(val).replace(",", "")) if val not in (None, "") else None
        except ValueError:
            val = None
        if not ent or not period or val is None:
            skipped += 1
            continue
        llc = resolve_llc(str(ent), site_map)
        if not llc:
            unresolved.add(str(ent))
            continue
        key = (llc, period[0], period[1])
        agg[key] = agg.get(key, 0.0) + val

    print(f"aggregated {len(agg)} (llc, year, month) values; skipped {skipped} rows")
    if unresolved:
        print(f"UNRESOLVED entities ({len(unresolved)}): {sorted(unresolved)}")

    if args.dry_run:
        for (llc, y, m), v in sorted(agg.items())[:12]:
            print(f"  {llc} {y}-{m:02d}: {v:,.0f} kWh")
        print("[DRY RUN] nothing written")
        return

    with get_connection("om") as conn:
        for (llc, y, m), v in agg.items():
            conn.execute(
                "INSERT INTO weather_adjusted_baseline (project_co, year, month, "
                "wa_expected_kwh, source) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (project_co, year, month) DO UPDATE SET "
                "wa_expected_kwh = EXCLUDED.wa_expected_kwh, source = EXCLUDED.source",
                (llc, y, m, v, args.source))
    print(f"upserted {len(agg)} weather_adjusted_baseline rows")


if __name__ == "__main__":
    main()
