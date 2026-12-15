#!/usr/bin/env python3
"""Fetch current avoided-cost utility rates per site and write them into the
term configs (contracts.json guarantee params + entities.json offset value).

Two free federal services:
  1. developer.nlr.gov utility_rates v3  → which utility serves each site
     (rate values there are 2012-vintage — identification only)
  2. api.eia.gov v2 retail-sales         → CURRENT average retail price
     (monthly, by state + sector; trailing-12-month average used here)

Usage:
  EIA_API_KEY=... python3 scripts/fetch_utility_rates.py [--dry-run]
  (EIA_API_KEY may also live in .env.local)
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core.config_loader import config_path  # noqa: E402

NLR = "https://developer.nlr.gov/api/utility_rates/v3.json"
EIA = "https://api.eia.gov/v2/electricity/retail-sales/data/"

def _env():
    """Load .env.local into the environment (kept for backwards compat)."""
    env_path = ROOT / ".env.local"
    if env_path.exists():
        from core.env_local import apply_env_local   # compose `$$` -> `$`
        apply_env_local(env_path)


def _eia_api_key():
    """Resolve the EIA API key.

    Order:
      1. SECRET_EIA_API_KEY (JSON {"api_key": ...}, from cloud-entrypoint.sh)
      2. bare EIA_API_KEY env var (backwards-compatible)
      3. credentials/eia-api-key.json (canonical local-dev store, gitignored)
    """
    raw = os.environ.get("SECRET_EIA_API_KEY", "").strip()
    if raw:
        try:
            val = (json.loads(raw).get("api_key") or "").strip()
            if val:
                return val
        except Exception:
            pass
    bare = os.environ.get("EIA_API_KEY", "").strip()
    if bare:
        return bare
    try:
        data = json.loads((ROOT / "credentials" / "eia-api-key.json").read_text())
        return (data.get("api_key") or "").strip()
    except Exception:
        return ""

def get_utility(lat, lon):
    url = f"{NLR}?api_key=DEMO_KEY&lat={lat}&lon={lon}"
    d = json.load(urllib.request.urlopen(url, timeout=20)).get("outputs", {})
    return d.get("utility_name")

def eia_avg_price(key, state, sector):
    """Trailing-12mo average retail price (cents/kWh → $/kWh)."""
    sector_ids = {"residential": "RES", "commercial": "COM", "industrial": "IND"}
    params = {
        "api_key": key, "frequency": "monthly",
        "data[0]": "price",
        "facets[stateid][]": state,
        "facets[sectorid][]": sector_ids[sector],
        "sort[0][column]": "period", "sort[0][direction]": "desc",
        "length": "12",
    }
    url = EIA + "?" + urllib.parse.urlencode(params)
    d = json.load(urllib.request.urlopen(url, timeout=30))
    rows = d.get("response", {}).get("data", [])
    prices = [float(r["price"]) for r in rows if r.get("price") is not None]
    if not prices:
        return None, None
    period = f"{rows[-1]['period']}..{rows[0]['period']}"
    return round(sum(prices) / len(prices) / 100.0, 4), period   # $/kWh

def main():
    _env()
    dry = "--dry-run" in sys.argv
    key = _eia_api_key()
    if not key:
        print("EIA_API_KEY not set (free: eia.gov/opendata). Utility identification only.")
    sites = json.load(open(config_path("site-locations.json")))["sites"]
    results = {}
    for s in sites:
        util = s.get("utility")  # cached NLR result; lookup only when absent
        if not util:
            util = get_utility(s["lat"], s["lon"])
            time.sleep(1.1)  # DEMO_KEY politeness
        rate = period = None
        if key:
            rate, period = eia_avg_price(key, s["state"], s["sector"])
        results[s["project_co"]] = {"utility": util, "sector": s["sector"],
                                  "state": s["state"], "rate": rate, "period": period}
        print(f"  {s['project_co'][:36]:36} {util or '?':38.38} "
              f"{s['sector'][:3]} {('$%.4f/kWh' % rate) if rate else '—'}")
    if dry or not key:
        return

    def basis_note(r):
        return (f"EIA trailing-12mo avg retail price, {r['state']} "
                f"{r['sector']} ({r['period']}); utility: {r['utility']} "
                f"(NLR territory lookup). Approximation of the contractual "
                f"'Utility Rate' — replace with tariff-exact value if needed.")

    # contracts.json: guarantee shortfall economics for guarantee LLCs
    cpath = config_path("contracts.json")
    cfg = json.load(open(cpath))
    n = 0
    for c in cfg["contracts"]:
        if c["contract_type"] != "ppa":
            continue
        g = (c.get("terms") or {}).get("production_guarantee")
        r = results.get(c["project_co"])
        if not g or not r or not r["rate"]:
            continue
        contract_rate = c["terms"].get("rate_per_kwh") or 0
        g["utility_rate_per_kwh"] = r["rate"]
        g["utility_rate_basis"] = basis_note(r)
        # Reduced Savings = (Utility Rate − Contract Price) × shortfall kWh
        g["shortfall_rate_per_kwh"] = round(max(r["rate"] - contract_rate, 0), 4)
        n += 1
    json.dump(cfg, open(cpath, "w"), indent=2)
    print(f"\ncontracts.json: {n} guarantees updated (utility_rate + shortfall_rate)")

    # entities.json: an offset-model entity is valued at the retail rate at its location
    epath = config_path("entities.json")
    ents = json.load(open(epath))
    for e in ents["entities"]:
        r = results.get(e["legal_name"])
        if e.get("revenue_model") == "offset" and r and r["rate"]:
            e["offset_value_per_kwh"] = r["rate"]
            e["offset_value_basis"] = basis_note(r)
            print(f"entities.json: {e['legal_name']} offset_value_per_kwh = ${r['rate']}/kWh")
    json.dump(ents, open(epath, "w"), indent=2)
    print("\nNow run: python3 scripts/sync_finance_terms.py  (writes guarantees to DB)")

if __name__ == "__main__":
    main()
