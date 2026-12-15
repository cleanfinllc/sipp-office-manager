"""
2_triage.py -- Economic dispatch engine and lifecycle manager for O&M incidents.

Runs after 1_parse_alsoEnergy.py. Performs four checks every day:

  1. PRIORITY CLASSIFICATION -- assigns HIGH_PRIORITY or BATCH to any MONITORING
     incident that doesn't yet have a priority (e.g. came from AE Format A alert
     before the daily brief confirmed it).

  2. BATCH TIMEOUT -- escalates BATCH incidents still open after 14 days with no
     second fault trigger.

  3. VENDOR NO-REPLY -- flags DISPATCHED incidents where the vendor has not replied
     in 3 days. Creates an escalation draft marker so 3_dispatch.py can send it.

  4. CLOSEOUT DETECTION -- moves incidents to PENDING_CLOSEOUT when both conditions
     are met: (a) AE daily brief shows Normal (ae_normal_at set) AND (b) vendor has
     sent a completion signal (vendor_confirmed=1).

Revenue model (updated):
  Sun hours are derived from the CF Excel attachment (hourly data). For each hour,
  if ANY inverter at the site has non-zero CF, that hour counts as a "sun hour"
  (binary indicator). This gives actual daylight hours (12-16h in summer).

  Formula:
    daily_loss   = inv_kW × daylight_hours × (avg_site_CF / 100) × ppa_rate
    risk_7day    = daily_loss × 7
    avg_truck    = avg invoice_history cost (LLC + aliases, last 3 yrs, O&M types)

  Priority rules:
    - fault_type = Non-Working    -> always HIGH_PRIORITY (skip revenue calc)
    - fault_type = Underperforming -> economic dispatch on PARTIAL loss:
        partial_loss = inv_kW × daylight_h × (avg_CF - actual_CF) / 100 × ppa_rate
        IF partial_loss × 7 > avg_truck -> HIGH_PRIORITY, else BATCH
    - Unknown/AE-only incidents   -> full economic dispatch

  Inverter kW resolution (in order):
    1. inverter_registry.rated_kw via inverter_id
    2. Partial name match against inverter_registry for same site
    3. kW parsed from inverter name string (e.g. "SMA CORE-1 62kW")
    4. site_kw / inverter count at site
    5. Full site kW (last resort)

Usage:
  python scripts\\2_triage.py           # run all checks
  python scripts\\2_triage.py --dry-run # show what would change, no DB writes
"""

import sys
import os
import re
import json
import argparse
from datetime import datetime, timedelta

def _parse_dt(dt_str) -> datetime | None:
    """Parse an ISO datetime string from the DB, stripping any timezone info so it
    stays naive and comparable with datetime.now() regardless of whether the column
    was written with or without a UTC offset."""
    if not dt_str:
        return None
    dt = datetime.fromisoformat(str(dt_str))
    return dt.replace(tzinfo=None) if dt.tzinfo else dt

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)

from core.config_loader import get_config, module_config_path
from core.incident_state import transition
from db.connection import get_connection

# Initialize config loader
CONFIG = get_config()

# Dispatch-relevant invoice cost types (these drive truck roll cost estimates)
DISPATCH_COST_TYPES = (
    'O&M / Service',
    'Electrical / Equipment',
    'Preventative Maintenance',
)

# -- Config --------------------------------------------------------------------

def load_config():
    with open(module_config_path("om-manager", "om-config.json"), encoding="utf-8") as f:
        return json.load(f)

def load_site_map():
    try:
        with open(module_config_path("om-manager", "ae-site-map.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

# -- DB helpers ----------------------------------------------------------------

def open_db():
    return get_connection("om")

def save_db(conn):
    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# Site / inverter resolution helpers
# ---------------------------------------------------------------------------

def resolve_site_id(conn, ae_site_name, site_map=None):
    """
    Resolve site_id from ae_site_name when the incident doesn't have one.
    Tries (in order):
      1. Another incident with the same ae_site_name that has a site_id
      2. AE_SITE_MAP site_to_llc → site_registry lookup
      3. Fuzzy word match against site_registry.short_name / project_co
    Returns site_id (int) or None.
    """
    if not ae_site_name:
        return None

    # 1. Existing incident with same AE site name
    row = conn.execute("""
        SELECT site_id FROM incident_tracker
        WHERE ae_site_name = ? AND site_id IS NOT NULL
        LIMIT 1
    """, (ae_site_name,)).fetchone()
    if row:
        return int(row["site_id"])

    # 2. AE_SITE_MAP lookup
    if site_map:
        project_co = site_map.get("site_to_llc", {}).get(ae_site_name)
        if project_co:
            row = conn.execute(
                "SELECT site_id FROM site_registry WHERE project_co = ? LIMIT 1",
                (project_co,)
            ).fetchone()
            if row:
                return int(row["site_id"])

    # 3. Fuzzy word match — try significant words from the site name
    words = [w for w in ae_site_name.split() if len(w) > 4]
    for w in words[:3]:
        row = conn.execute("""
            SELECT site_id FROM site_registry
            WHERE project_co LIKE ? OR short_name LIKE ?
            LIMIT 1
        """, (f"%{w}%", f"%{w}%")).fetchone()
        if row:
            return int(row["site_id"])

    return None

def parse_kw_from_name(name):
    """
    Extract rated kW from an inverter name string.
    Handles patterns like:
      'SMA CORE-1 62kW - Inv 3'         → 62.0
      'SMA Sunny Tripower Core1 50-US'  → 50.0  (model number)
      'SMA STP 33000TL'                 → 33.0
      'Inverter - 1.6 POI # 1'          → None  (1.6 is a string ID, not kW)
    Returns float or None.
    """
    if not name:
        return None

    # Explicit kW label: "62kW", "62 kW"
    m = re.search(r'\b(\d{2,4}(?:\.\d+)?)\s*kW\b', name, re.IGNORECASE)
    if m:
        val = float(m.group(1))
        if 5.0 <= val <= 5000.0:  # sanity range
            return val

    # SMA model numbers often embed kW: STP33000 → 33kW, STP62000 → 62kW
    m = re.search(r'STP\s*(\d{2,4})(?:00)?TL', name, re.IGNORECASE)
    if m:
        val = float(m.group(1))
        # SMA STP model numbers are in W×100 (STP33000 = 33kW) or plain kW
        if val > 500:
            val = val / 1000.0
        if 5.0 <= val <= 500.0:
            return val

    return None

def resolve_inverter_kw(conn, incident, site_id, site_kw):
    """
    Return best kW estimate for the specific inverter in this incident.
    Resolution order:
      1. inverter_registry.rated_kw via inverter_id (already linked)
      2. Partial name match against inverter_registry (same site)
      3. kW parsed from inverter name string
      4. site_kw / inverter_count at site
      5. Full site_kw (last resort)
    Also returns the inverter_id if newly resolved (so caller can update DB).
    Returns (kw: float, resolved_inverter_id: int|None).
    """
    inv_name = incident["ae_inverter_name"] or ""

    # 1. Direct link via inverter_id
    if incident["inverter_id"]:
        row = conn.execute(
            "SELECT rated_kw FROM inverter_registry WHERE inverter_id=?",
            (incident["inverter_id"],)
        ).fetchone()
        if row and row["rated_kw"]:
            return float(row["rated_kw"]), incident["inverter_id"]

    # 2. Name match against inverter_registry for same site
    if site_id and inv_name:
        # Try exact match first
        row = conn.execute("""
            SELECT inverter_id, rated_kw FROM inverter_registry
            WHERE site_id = ? AND ae_inverter_name = ?
        """, (site_id, inv_name)).fetchone()
        if not row and len(inv_name) >= 10:
            # Partial prefix match (first 20 chars)
            row = conn.execute("""
                SELECT inverter_id, rated_kw FROM inverter_registry
                WHERE site_id = ? AND ae_inverter_name LIKE ?
                LIMIT 1
            """, (site_id, inv_name[:20] + "%")).fetchone()
        if row and row["rated_kw"]:
            return float(row["rated_kw"]), int(row["inverter_id"])

    # 3. Parse kW from the inverter name string
    parsed_kw = parse_kw_from_name(inv_name)
    if parsed_kw:
        return parsed_kw, None

    # 4. site_kw / inverter count (per-site average)
    if site_id:
        n_inv = conn.execute(
            "SELECT COUNT(*) n FROM inverter_registry WHERE site_id=?",
            (site_id,)
        ).fetchone()["n"]
        if n_inv > 0:
            return round(site_kw / n_inv, 2), None

    # 5. Full site kW — last resort
    return site_kw, None

# ---------------------------------------------------------------------------
# Economic dispatch helpers
# ---------------------------------------------------------------------------

def get_sun_hours_and_cf(conn, ae_site_name, project_co, config):
    """
    Return (daylight_hours, avg_cf_pct) for a site.

    daylight_hours: average count of hours per day where at least one inverter
                    had non-zero CF (binary indicator from CF Excel attachment).
                    Valid range 1–20h; values outside this are rejected as parser
                    artifacts.

    avg_cf_pct:     average capacity factor (%) across all inverters and days
                    in 30-day rolling window.  Negative values (parser
                    artifacts, e.g. Entity5) are excluded.

    Falls back to per-site defaults if cf_daily_summary has insufficient data.
    """
    row = conn.execute("""
        SELECT
            AVG(CASE WHEN sun_hours BETWEEN 1 AND 20 THEN sun_hours ELSE NULL END) avg_sun,
            AVG(CASE WHEN avg_cf_pct BETWEEN 0 AND 100  THEN avg_cf_pct ELSE NULL END) avg_cf,
            COUNT(*)                                                              n_days,
            COUNT(CASE WHEN sun_hours BETWEEN 1 AND 20 THEN 1 END)               n_sun,
            COUNT(CASE WHEN avg_cf_pct BETWEEN 0 AND 100 THEN 1 END)             n_cf
        FROM cf_daily_summary
        WHERE ae_site_name = ?
          AND report_date::date >= CURRENT_DATE - INTERVAL '30 days'
    """, (ae_site_name,)).fetchone()

    thresholds = config.get("thresholds", {})
    
    # Load defaults from config/entities.json
    entity = CONFIG.get_entity_by_name(project_co)
    region_default_sun = (
        (entity.get("daylight_hours_default") if entity else None) or
        float(thresholds.get("default_sun_hours_ca", 13.5))
    )
    region_default_cf = (
        (entity.get("cf_default_pct") if entity else None) or
        float(thresholds.get("default_avg_cf_pct", 25.0))
    )

    sun_hours = (row["avg_sun"] if row and row["n_sun"] >= 3 else None) or region_default_sun
    avg_cf    = (row["avg_cf"]  if row and row["n_cf"]  >= 3 else None) or region_default_cf

    return round(float(sun_hours), 1), round(float(avg_cf), 1)

def get_avg_truck_roll(conn, project_co, config):
    """
    Calculate average dispatch cost for this LLC from invoice_history (last 3 yrs).
    Uses DISPATCH_COST_TYPES only. Matches all known invoice name aliases via
    config/entities.json so short/variant names in spreadsheet import are caught.
    Falls back to OM_CONFIG default_truck_roll_cost_usd if no history.
    """
    # Load aliases from config/entities.json
    entity = CONFIG.get_entity_by_name(project_co)
    aliases = entity.get("invoice_name_aliases", [project_co]) if entity else [project_co]
    
    cutoff_year = datetime.now().year - 3
    placeholders = ",".join("?" * len(aliases))
    cost_ph      = ",".join("?" * len(DISPATCH_COST_TYPES))

    row = conn.execute(f"""
        SELECT AVG(amount_usd) avg_cost, COUNT(*) n
        FROM invoice_history
        WHERE project_co IN ({placeholders})
          AND (year IS NULL OR year >= ?)
          AND cost_type IN ({cost_ph})
          AND amount_usd > 0
    """, (*aliases, cutoff_year, *DISPATCH_COST_TYPES)).fetchone()

    if row and row["avg_cost"] is not None and row["n"] > 0:
        return float(row["avg_cost"]), int(row["n"])

    default = float(config.get("thresholds", {}).get("default_truck_roll_cost_usd", 1500))
    return default, 0

def _parse_cf_from_fault_details(fault_details):
    """
    Extract CF% from fault_details string like 'CF=30.5%' or 'CF:22.4'.
    Returns float or None.
    """
    if not fault_details:
        return None
    m = re.search(r"CF\s*[=:]\s*([\d.]+)", fault_details, re.IGNORECASE)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    return None

def detect_site_wide_outage(conn, incident, site_id):
    """
    Returns True if this incident represents a site-wide outage, meaning the
    full site_kw should be used for revenue calculations rather than a single
    inverter's kW.

    Two triggers:
      (a) Device is a revenue meter, Acuvim, or communication hub — these
          affect the whole site's production and/or billing visibility.
      (b) 3 or more inverters at the same site are concurrently Non-Working —
          indicates a site-level failure (comms outage, main breaker, grid issue)
          rather than an individual inverter fault.
    """
    inv_name = (incident["ae_inverter_name"] or "").lower()

    # (a) Revenue meter / communication device keywords
    meter_keywords = [
        "acuvim", "revenue meter", "production meter",
        "comm hub", "communication hub", "data logger", "gateway",
    ]
    if any(k in inv_name for k in meter_keywords):
        return True
    # Bare "meter" word — but not if it's part of an inverter brand name
    if re.search(r'\bmeter\b', inv_name) and "inverter" not in inv_name:
        return True

    # (b) Multiple inverters simultaneously Non-Working at this site
    if site_id:
        nw_count = conn.execute("""
            SELECT COUNT(DISTINCT ae_inverter_name) n
            FROM incident_tracker
            WHERE site_id  = ?
              AND status   NOT IN ('CLOSED')
              AND (fault_type  LIKE '%Non-Working%'
                   OR fault_details IN ('CF~0', 'Off'))
              AND detected_at::timestamptz >= NOW() - INTERVAL '7 days'
        """, (site_id,)).fetchone()["n"]

        if nw_count >= 3:
            return True

    return False

def calculate_revenue_at_risk(conn, incident, config, site_map=None):
    """
    Run the economic dispatch formula.

    Revenue model:
      daily_loss = inv_kW × daylight_hours × (avg_site_CF / 100) × ppa_rate

    For Underperforming incidents, uses PARTIAL loss:
      partial_daily = inv_kW × daylight_hours × (avg_CF - actual_CF) / 100 × ppa_rate

    Returns dict:
      {
        daily_loss_usd, risk_7day_usd, avg_truck_usd, truck_invoice_count,
        inv_kw_used, sun_hours, avg_cf_pct, priority,
        resolved_inverter_id   (int|None — set if inverter resolved by name match),
      }
    """
    ae_site  = incident["ae_site_name"] or ""
    fault    = (incident["fault_type"] or "").lower()

    # -- Resolve site_id --------------------------------------------------
    site_id = incident["site_id"]
    if not site_id:
        site_id = resolve_site_id(conn, ae_site, site_map)

    if not site_id:
        # Cannot determine site — conservative default
        default_truck = float(config.get("thresholds", {}).get("default_truck_roll_cost_usd", 1500))
        return dict(daily_loss_usd=0.0, risk_7day_usd=0.0,
                    avg_truck_usd=default_truck, truck_invoice_count=0,
                    inv_kw_used=0.0, sun_hours=0.0, avg_cf_pct=0.0,
                    priority="BATCH", resolved_inverter_id=None)

    # -- Site data --------------------------------------------------------
    sr = conn.execute(
        "SELECT project_co, system_kw_dc, ppa_rate_per_kwh FROM site_registry WHERE site_id=?",
        (site_id,)
    ).fetchone()
    if not sr or not sr["system_kw_dc"]:
        default_truck = float(config.get("thresholds", {}).get("default_truck_roll_cost_usd", 1500))
        return dict(daily_loss_usd=0.0, risk_7day_usd=0.0,
                    avg_truck_usd=default_truck, truck_invoice_count=0,
                    inv_kw_used=0.0, sun_hours=0.0, avg_cf_pct=0.0,
                    priority="BATCH", resolved_inverter_id=None)

    project_co  = sr["project_co"]
    site_kw   = float(sr["system_kw_dc"])

    # -- Valuation rate (PPA rate or offset avoided-cost) ----------------
    from core.portfolio import value_per_kwh
    ppa_rate = value_per_kwh(project_co)      # None for offset entities without a set rate

    # -- Detect site-wide outage (meter failure or all inverters down) --------
    is_site_wide = detect_site_wide_outage(conn, incident, site_id)

    # -- Inverter kW (best available estimate) ----------------------------
    if is_site_wide:
        # Revenue meter or comms failure affects the entire site
        inv_kw, resolved_inv_id = site_kw, None
    else:
        inv_kw, resolved_inv_id = resolve_inverter_kw(conn, incident, site_id, site_kw)

    # -- Sun hours & site avg CF (from cf_daily_summary, binary approach) -
    sun_hours, avg_cf = get_sun_hours_and_cf(conn, ae_site, project_co, config)

    # -- Truck roll benchmark ---------------------------------------------
    avg_truck, truck_n = get_avg_truck_roll(conn, project_co, config)

    # -- Revenue calculation by fault type --------------------------------
    if ppa_rate is not None:
        if "non-working" in fault or incident["fault_details"] in ("CF~0", "Off"):
            daily_loss = inv_kw * sun_hours * (avg_cf / 100.0) * ppa_rate
        elif "underperforming" in fault:
            actual_cf = _parse_cf_from_fault_details(incident["fault_details"])
            if actual_cf is not None and actual_cf < avg_cf:
                cf_delta   = (avg_cf - actual_cf) / 100.0
                daily_loss = inv_kw * sun_hours * cf_delta * ppa_rate
            else:
                daily_loss = inv_kw * sun_hours * 0.20 * ppa_rate
        else:
            daily_loss = inv_kw * sun_hours * (avg_cf / 100.0) * ppa_rate
    else:
        daily_loss = None  # offset entity — no $ rate available

    # All truck-roll scenarios: 2 weeks to schedule + 2 weeks return visit = 28 days.
    # Configurable via om-config.json → thresholds.expected_downtime_days.
    downtime_days = float(config.get("thresholds", {}).get("expected_downtime_days", 28))

    if ppa_rate is not None:
        risk     = daily_loss * downtime_days
        priority = "HIGH_PRIORITY" if risk > avg_truck else "BATCH"
    else:
        # Offset entity without a set rate → cannot compute $ risk.
        # Priority is kWh-tiered: >500 kWh/day → HIGH_PRIORITY, else BATCH.
        risk     = None
        daily_kwh = inv_kw * sun_hours * (avg_cf / 100.0) if avg_cf else 0
        priority = "HIGH_PRIORITY" if daily_kwh > 500 else "BATCH"

    return dict(
        daily_loss_usd         = round(daily_loss, 2) if ppa_rate is not None else None,
        risk_7day_usd          = round(risk, 2) if risk is not None else None,
        avg_truck_usd          = round(avg_truck, 2),
        truck_invoice_count    = truck_n,
        inv_kw_used            = round(inv_kw, 2),
        sun_hours              = sun_hours,
        avg_cf_pct             = avg_cf,
        priority               = priority,
        resolved_inverter_id   = resolved_inv_id,
        site_wide_outage       = is_site_wide,
        expected_downtime_days = int(downtime_days),
    )

# -- Check 1: Priority classification ------------------------------------------

def classify_new_incidents(conn, config, dry_run=False):
    """
    Assign priority to MONITORING incidents that have been continuously open
    for >= confirmation_days (default 3). Incidents younger than this window
    are logged as WATCHING — they may self-resolve without any truck roll.

    This gate filters communication glitches, transient AE alert storms, and
    brief inverter dropouts that come back online within a day or two.

    Non-Working  → always HIGH_PRIORITY once confirmed (total loss).
    Underperform → economic dispatch on partial loss.
    Unknown/AE   → economic dispatch on full loss (conservative).
    Site-wide    → uses full site_kw (meter failure or all inverters down).
    """
    print("\n-- Check 1: Priority Classification ---------------------------------")

    confirmation_days = config.get("thresholds", {}).get("confirmation_days", 3)
    cutoff = (datetime.now() - timedelta(days=confirmation_days)).isoformat()

    # --- Incidents still inside the confirmation window (not yet actionable) ---
    pending = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status   = 'MONITORING'
          AND priority IS NULL
          AND detected_at > ?
        ORDER BY detected_at
    """, (cutoff,)).fetchall()

    if pending:
        print(f"  Watching (< {confirmation_days}-day confirmation window): {len(pending)}")
        for inc in pending:
            age = (datetime.now() - _parse_dt(inc["detected_at"])).days
            site_hint = ""
            inv_lower = (inc["ae_inverter_name"] or "").lower()
            if any(k in inv_lower for k in ["acuvim", "meter", "comm", "gateway"]):
                site_hint = " [SITE-WIDE CANDIDATE]"
            print(f"  -> WATCHING day {age}/{confirmation_days} | "
                  f"{inc['ae_site_name'][:32]} | "
                  f"{inc['ae_inverter_name'][:28]}{site_hint}")

    # --- Incidents confirmed >= confirmation_days — ready to classify & dispatch ---
    unclassified = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status   = 'MONITORING'
          AND priority IS NULL
          AND detected_at <= ?
        ORDER BY detected_at
    """, (cutoff,)).fetchall()

    print(f"  Confirmed incidents (>= {confirmation_days} days continuous): {len(unclassified)}")
    if not unclassified:
        return

    site_map = load_site_map()

    for inc in unclassified:
        fault = (inc["fault_type"] or "").lower()

        # Resolve site_id — needed for site-wide detection regardless of fault type
        site_id = inc["site_id"]
        if not site_id:
            site_id = resolve_site_id(conn, inc["ae_site_name"], site_map)
        is_site_wide = detect_site_wide_outage(conn, inc, site_id)

        if "non-working" in fault or inc["fault_details"] in ("CF~0", "Off"):
            # Always HIGH_PRIORITY — total loss confirmed over multiple days
            priority        = "HIGH_PRIORITY"
            daily_loss      = 0.0
            rev_risk        = 0.0
            avg_truck       = 0.0
            inv_kw          = 0.0
            sun_h           = 0.0
            avg_cf          = 0.0
            truck_n         = 0
            resolved_inv_id = None
            site_tag        = " [SITE-WIDE]" if is_site_wide else ""
            label           = f"Non-Working → always HIGH_PRIORITY{site_tag}"

        else:
            # Economic dispatch (Underperforming uses partial loss; Unknown uses full)
            result          = calculate_revenue_at_risk(conn, inc, config, site_map)
            is_site_wide    = result.get("site_wide_outage", is_site_wide)
            priority        = result["priority"]
            daily_loss      = result["daily_loss_usd"]
            rev_risk        = result["risk_7day_usd"]
            avg_truck       = result["avg_truck_usd"]
            inv_kw          = result["inv_kw_used"]
            sun_h           = result["sun_hours"]
            avg_cf          = result["avg_cf_pct"]
            truck_n         = result["truck_invoice_count"]
            resolved_inv_id = result["resolved_inverter_id"]
            downtime        = result.get("expected_downtime_days", 28)
            site_tag        = " [SITE-WIDE]" if is_site_wide else ""

            if "underperforming" in fault:
                actual_cf = _parse_cf_from_fault_details(inc["fault_details"])
                cf_str    = (f"actual={actual_cf:.1f}% vs avg={avg_cf:.1f}%"
                             if actual_cf is not None else f"avg_CF={avg_cf:.1f}%")
                risk_s = f"${rev_risk:,.0f}" if rev_risk is not None else "N/A"
                label = (f"partial {downtime}d={risk_s} vs truck=${avg_truck:,.0f} "
                         f"({truck_n} inv) | {cf_str}{site_tag}")
            else:
                risk_s = f"${rev_risk:,.0f}" if rev_risk is not None else "N/A"
                label = (f"full {downtime}d={risk_s} vs truck=${avg_truck:,.0f} "
                         f"({truck_n} inv) | {inv_kw:.0f}kW×{sun_h}h×{avg_cf:.0f}%CF{site_tag}")

        print(f"  -> {priority:15s} | {inc['ae_site_name'][:32]} | "
              f"{inc['ae_inverter_name'][:28]} | {label}")

        if not dry_run:
            conn.execute("""
                UPDATE incident_tracker
                SET priority                 = ?,
                    daily_revenue_loss_usd   = ?,
                    revenue_at_risk_7day_usd = ?,
                    avg_truck_roll_cost_usd  = ?,
                    full_site_outage         = ?,
                    updated_at               = CURRENT_TIMESTAMP
                WHERE incident_id = ?
            """, (priority,
                  daily_loss if (daily_loss is not None and daily_loss > 0) else None,
                  rev_risk   if (rev_risk   is not None and rev_risk   > 0) else None,
                  avg_truck  if (avg_truck  is not None and avg_truck  > 0) else None,
                  1 if is_site_wide else 0,
                  inc["incident_id"]))

            # Persist newly-resolved inverter_id if name matching succeeded
            if resolved_inv_id and not inc["inverter_id"]:
                conn.execute("""
                    UPDATE incident_tracker SET inverter_id = ?
                    WHERE incident_id = ?
                """, (resolved_inv_id, inc["incident_id"]))

    if not dry_run:
        conn.commit()
        print(f"  [OK] Classified {len(unclassified)} incidents.")

# -- Check 1b: Refresh revenue on existing classified incidents ----------------

def refresh_revenue_figures(conn, config, dry_run=False):
    """
    Re-run revenue calculation on all open non-CLOSED incidents that already
    have a priority set. This keeps the revenue_at_risk figures current as
    cf_daily_summary accumulates more data. Does NOT change priority.
    """
    print("\n-- Check 1b: Refresh Revenue Figures --------------------------------")

    open_incs = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status NOT IN ('CLOSED')
          AND priority IS NOT NULL
          -- Vendor-reported site issues (wasps, weeds, access) have no
          -- generation loss, so the kW x CF x PPA model does not apply. Leaving
          -- them in would stamp a misleading $0 revenue-at-risk on work whose
          -- priority comes from reported severity instead.
          AND COALESCE(origin, 'alsoenergy') NOT IN ('vendor_email', 'pm_scheduled')
    """).fetchall()

    print(f"  Open incidents to refresh: {len(open_incs)}")
    site_map = load_site_map()
    updated = 0

    for inc in open_incs:
        fault = (inc["fault_type"] or "").lower()
        if "non-working" not in fault and inc["fault_details"] not in ("CF~0", "Off"):
            result = calculate_revenue_at_risk(conn, inc, config, site_map)
            if not dry_run:
                conn.execute("""
                    UPDATE incident_tracker
                    SET daily_revenue_loss_usd   = ?,
                        revenue_at_risk_7day_usd = ?,
                        avg_truck_roll_cost_usd  = ?,
                        updated_at               = CURRENT_TIMESTAMP
                    WHERE incident_id = ?
                """, (result["daily_loss_usd"] or None,
                      result["risk_7day_usd"]   or None,
                      result["avg_truck_usd"]   or None,
                      inc["incident_id"]))
                if result["resolved_inverter_id"] and not inc["inverter_id"]:
                    conn.execute(
                        "UPDATE incident_tracker SET inverter_id=? WHERE incident_id=?",
                        (result["resolved_inverter_id"], inc["incident_id"])
                    )
            updated += 1

        # Non-Working: still refresh using site CF avg
        else:
            result = calculate_revenue_at_risk(conn, inc, config, site_map)
            if not dry_run:
                conn.execute("""
                    UPDATE incident_tracker
                    SET daily_revenue_loss_usd   = ?,
                        revenue_at_risk_7day_usd = ?,
                        avg_truck_roll_cost_usd  = ?,
                        updated_at               = CURRENT_TIMESTAMP
                    WHERE incident_id = ?
                """, (result["daily_loss_usd"] or None,
                      result["risk_7day_usd"]   or None,
                      result["avg_truck_usd"]   or None,
                      inc["incident_id"]))
            updated += 1

    if not dry_run and updated:
        conn.commit()
    print(f"  [OK] Refreshed {updated} revenue figures.")

# -- Check 2: BATCH timeout escalation -----------------------------------------

def check_batch_timeout(conn, config, dry_run=False):
    """
    Escalate BATCH/MONITORING incidents that have been open longer than
    batch_timeout_days (default 14) without resolution.
    Sets status=BATCH_QUEUE so the operator reviews before dispatch.
    """
    print("\n-- Check 2: BATCH Timeout --------------------------------------------")

    timeout_days = config.get("thresholds", {}).get("batch_timeout_days", 14)
    cutoff = (datetime.now() - timedelta(days=timeout_days)).isoformat()

    timed_out = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status   = 'MONITORING'
          AND priority = 'BATCH'
          AND detected_at <= ?
    """, (cutoff,)).fetchall()

    print(f"  Timeout threshold: {timeout_days} days")
    print(f"  Timed-out BATCH incidents: {len(timed_out)}")

    for inc in timed_out:
        days_open = (datetime.now() -
                     _parse_dt(inc["detected_at"])).days
        print(f"  -> ESCALATE | {inc['ae_site_name'][:32]} | "
              f"{inc['ae_inverter_name'][:28]} | {days_open} days open")

        if not dry_run:
            transition(conn, inc, "batch_timeout",
                       note=f"Batch timeout {days_open} days -- queued for review")

    if not dry_run and timed_out:
        conn.commit()
        print(f"  [OK] Moved {len(timed_out)} incidents to BATCH_QUEUE.")
    elif not timed_out:
        print("  [OK] No BATCH timeouts.")

# -- Check 3: Vendor no-reply escalation ---------------------------------------

def check_vendor_no_reply(conn, config, dry_run=False):
    """
    Flag DISPATCHED incidents where the vendor has not replied in
    vendor_no_reply_escalation_days (default 3).
    Sets escalation_draft_created=0 marker so 3_dispatch.py knows to draft.
    """
    print("\n-- Check 3: Vendor No-Reply ------------------------------------------")

    no_reply_days = config.get("thresholds", {}).get(
        "vendor_no_reply_escalation_days", 3)
    cutoff = (datetime.now() - timedelta(days=no_reply_days)).isoformat()

    overdue = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status                  = 'DISPATCHED'
          AND dispatch_email_sent_at <= ?
          AND last_vendor_reply_at   IS NULL
          AND escalation_draft_created = 0
    """, (cutoff,)).fetchall()

    print(f"  No-reply threshold: {no_reply_days} days")
    print(f"  Overdue dispatches: {len(overdue)}")

    for inc in overdue:
        days_since = (datetime.now() -
                      _parse_dt(inc["dispatch_email_sent_at"])).days
        print(f"  -> ESCALATION DRAFT | {inc['ae_site_name'][:30]} | "
              f"{inc['ae_inverter_name'][:28]} | {days_since}d no reply")

        if not dry_run:
            conn.execute("""
                UPDATE incident_tracker
                SET escalation_draft_created = -1,
                    notes = COALESCE(notes || ' | ', '') ||
                            'No vendor reply after ' || ? || ' days -- escalation queued',
                    updated_at = CURRENT_TIMESTAMP
                WHERE incident_id = ?
            """, (days_since, inc["incident_id"]))

    if not dry_run and overdue:
        conn.commit()
        print(f"  [OK] Flagged {len(overdue)} incidents for escalation drafts.")
    elif not overdue:
        print("  [OK] No overdue dispatches.")

# -- Check 4: Closeout detection -----------------------------------------------

def check_closeout_conditions(conn, dry_run=False):
    """
    Move incidents to PENDING_CLOSEOUT when BOTH signals are present:
      (a) AE daily brief shows Normal  -> ae_normal_at IS NOT NULL
      (b) Vendor sent completion signal -> vendor_confirmed = 1

    PENDING_CLOSEOUT means admin closes the incident in the O&M Console
    to transition to CLOSED.

    Also auto-closes incidents that resolved during the 3-day confirmation
    window (never dispatched, never classified — transient faults).
    """
    print("\n-- Check 4: Closeout Detection ---------------------------------------")

    # -- Auto-close: resolved before confirmation window expired (no dispatch needed) --
    # (a) Never classified: resolved inside the confirmation window.
    # (b) An API-alert ticket whose alert CLEARED (ae_normal_at is set only by the
    #     alert reconcile / a Resolved notice for these, never by a CF reading) —
    #     it keeps the priority the alert gave it, so "priority IS NULL" alone left
    #     every cleared HIGH_PRIORITY/BATCH alert ticket open forever.
    # A vendor-involved ticket is never auto-closed here; a human closes it.
    auto_close = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status        IN ('MONITORING', 'BATCH_QUEUE')
          AND ae_normal_at  IS NOT NULL
          AND (priority IS NULL OR ae_alert_id IS NOT NULL)
          -- a stale ae_normal_at must not close a ticket whose inverter still
          -- reads faulty on the latest CF
          AND COALESCE((SELECT r.last_cf_status FROM inverter_registry r
                        WHERE r.inverter_id = incident_tracker.inverter_id), '')
              NOT IN ('non-working', 'underperforming')
    """).fetchall()

    if auto_close:
        print(f"  Auto-close (resolved within confirmation window): {len(auto_close)}")
        for inc in auto_close:
            print(f"  -> AUTO-CLOSE | {inc['ae_site_name'][:32]} | "
                  f"{inc['ae_inverter_name'][:28]}")
            if not dry_run:
                transition(conn, inc, "auto_close",
                           note="Auto-closed: self-resolved within confirmation window — no dispatch needed")
        if not dry_run:
            conn.commit()

    ready = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status           IN ('MONITORING', 'DISPATCHED',
                                   'VENDOR_CONFIRMED', 'PARTS_PENDING')
          AND ae_normal_at     IS NOT NULL
          AND vendor_confirmed  = 1
    """).fetchall()

    print(f"  Ready for closeout (both signals): {len(ready)}")

    for inc in ready:
        print(f"  -> PENDING_CLOSEOUT | {inc['ae_site_name'][:32]} | "
              f"{inc['ae_inverter_name'][:28]}")
        if not dry_run:
            transition(conn, inc, "closeout_ready")

    # Non-telemetry work (a wasp nest, a PM visit) has no AlsoEnergy signal
    # to wait for: `ae_normal_at` can never be set on a SITE ticket, so the
    # two-signal rule above left these reachable only by the console's Close
    # button. The vendor's own evidence — a service report or completion
    # attached by 7-vendor-correspondence.py, or a reply the thread monitor
    # read — is the whole signal. PENDING_CLOSEOUT, deliberately not CLOSED:
    # it keeps intake's one-open-ticket-per-(site, trade) merge active, so a
    # late "any update on the wasps?" lands on this ticket instead of opening
    # a fresh one. The human still clicks Close. A completed PM ticket also
    # completes its work order, so the scheduler does not re-raise it.
    site_ready = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status IN ('MONITORING', 'DISPATCHED', 'VENDOR_CONFIRMED', 'PARTS_PENDING')
          AND vendor_confirmed = 1
          AND COALESCE(origin, 'alsoenergy') IN ('vendor_email', 'pm_scheduled')
    """).fetchall()
    print(f"  Ready for closeout (vendor-confirmed site work): {len(site_ready)}")
    for inc in site_ready:
        print(f"  -> PENDING_CLOSEOUT | {inc['ae_site_name'][:32]} | "
              f"{(inc['work_category'] or inc['fault_type'] or '')[:28]} | {inc['origin']}")
        if not dry_run:
            transition(conn, inc, "closeout_ready",
                       note="Vendor confirmed completion — awaiting close")
            conn.execute("""
                UPDATE pm_work_orders
                SET status = 'complete',
                    completed_at = COALESCE(completed_at, CURRENT_DATE)
                WHERE incident_id = ? AND status != 'complete'
            """, (inc["incident_id"],))
    ready = list(ready) + list(site_ready)

    # Advisory: AE Normal but vendor not yet confirmed
    ae_normal_only = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status        IN ('DISPATCHED', 'VENDOR_CONFIRMED')
          AND ae_normal_at  IS NOT NULL
          AND vendor_confirmed = 0
    """).fetchall()

    if ae_normal_only:
        print(f"\n  (!) AE Normal but awaiting vendor confirmation: {len(ae_normal_only)}")
        for inc in ae_normal_only:
            print(f"    {inc['ae_site_name'][:32]} | {inc['ae_inverter_name'][:28]} "
                  f"| vendor_confirmed=0")

    if not dry_run and ready:
        conn.commit()
        print(f"  [OK] Moved {len(ready)} incidents to PENDING_CLOSEOUT.")
    elif not ready:
        print("  [OK] No new closeout conditions met.")

# -- Summary -------------------------------------------------------------------

def print_dashboard(conn, config):
    """Print a quick open-incident dashboard after triage runs."""
    print("\n-- Open Incident Dashboard -------------------------------------------")

    rows = conn.execute("""
        SELECT
            it.status,
            it.priority,
            COUNT(*) n,
            SUM(it.revenue_at_risk_7day_usd) total_risk
        FROM incident_tracker it
        WHERE it.status NOT IN ('CLOSED')
        GROUP BY it.status, it.priority
        ORDER BY
            CASE it.priority
                WHEN 'HIGH_PRIORITY' THEN 0
                WHEN 'BATCH'         THEN 1
                ELSE 2
            END,
            it.status
    """).fetchall()

    total_risk = 0.0
    for r in rows:
        risk_str = (f"  ${r['total_risk']:>10,.0f} at risk"
                    if r["total_risk"] else "")
        print(f"  {str(r['status']):20s} {str(r['priority'] or '--'):15s} "
              f"{r['n']:3d} incidents{risk_str}")
        if r["total_risk"]:
            total_risk += r["total_risk"]

    if total_risk:
        print(f"\n  Total 7-day revenue at risk: ${total_risk:,.0f}")

    # HIGH_PRIORITY ready for dispatch
    hp_ready = conn.execute("""
        SELECT ae_site_name, ae_inverter_name, revenue_at_risk_7day_usd,
               daily_revenue_loss_usd, avg_truck_roll_cost_usd
        FROM incident_tracker
        WHERE status   = 'MONITORING'
          AND priority = 'HIGH_PRIORITY'
        ORDER BY revenue_at_risk_7day_usd DESC NULLS LAST
    """).fetchall()

    if hp_ready:
        print(f"\n  ! HIGH_PRIORITY ready for dispatch ({len(hp_ready)}):")
        for r in hp_ready:
            risk  = f"${r['revenue_at_risk_7day_usd']:,.0f}/28d" if r["revenue_at_risk_7day_usd"] else "--"
            truck = f"${r['avg_truck_roll_cost_usd']:,.0f}" if r["avg_truck_roll_cost_usd"] else "--"
            print(f"    {r['ae_site_name'][:35]} | {r['ae_inverter_name'][:28]} "
                  f"| {risk} vs truck {truck}")

    # BATCH_QUEUE needing admin review
    bq = conn.execute("""
        SELECT ae_site_name, ae_inverter_name, detected_at,
               revenue_at_risk_7day_usd, avg_truck_roll_cost_usd
        FROM incident_tracker WHERE status = 'BATCH_QUEUE'
    """).fetchall()
    if bq:
        print(f"\n  [LIST] BATCH_QUEUE awaiting review ({len(bq)}):")
        for r in bq:
            days = (datetime.now() -
                    _parse_dt(r["detected_at"])).days
            risk  = f"${r['revenue_at_risk_7day_usd']:,.0f}/28d" if r["revenue_at_risk_7day_usd"] else "--"
            truck = f"${r['avg_truck_roll_cost_usd']:,.0f}" if r["avg_truck_roll_cost_usd"] else "--"
            print(f"    {r['ae_site_name'][:35]} | {r['ae_inverter_name'][:28]} "
                  f"| {days}d | {risk} vs truck {truck}")

# -- Check 5: Correlation filter (A3) ------------------------------------------

# Marker that makes the note append idempotent: the check ran once a day for
# 14 days on Westbrook and appended the identical demotion note 13 times.
_A3_NOTE_PREFIX = "A3 correlation: "
_A3_OUTAGE_TAG  = "A3 correlation: SITE OUTAGE"


def _append_note_once(conn, incident_id, notes, text, marker=None):
    """Append `text` to the ticket's notes unless `marker` (default: the text
    itself) is already there. The drop% inside a basis changes day to day
    (100%, 91%, 87% on one dead site), so callers pass the stable part."""
    if (marker or text) in (notes or ""):
        return
    conn.execute("""
        UPDATE incident_tracker
        SET notes = COALESCE(notes || ' | ', '') || ?
        WHERE incident_id = ?
    """, (text, incident_id))


def run_correlation_check(conn, config=None, dry_run=False):
    """
    Run cross-inverter correlation for all MONITORING/HIGH_PRIORITY incidents.

    If classify_site_drop() identifies a weather/grid transient (suppressed=True),
    downgrade the incident to BATCH priority with a note explaining the suppression.

    If it identifies a SITE OUTAGE — a majority of the site's inverters at ~0% CF
    (catastrophic, immediate), or a uniform drop that has persisted past
    `confirmation_days` — the ticket is made HIGH_PRIORITY with
    full_site_outage=1 so dispatch Action 1 rolls a truck. That classification
    is never suppressed. Until 2026-11-09 this check saw "100% of inverters
    non-working" and called it weather every morning: NVSD Hartley Westbrook sat
    at 0 kWh for 14 days while the CF feed re-raised four tickets to
    HIGH_PRIORITY and this check demoted them again before dispatch ran.
    """
    print("\n-- Check 5: Correlation Filter (A3) ---------------------------------")

    try:
        from core.monitoring.correlation import classify_site_drop
    except ImportError:
        print("  [SKIP] core.monitoring.correlation not available")
        return

    from datetime import date as date_cls

    report_date = date_cls.today()
    thresholds = (config or {}).get("thresholds", {})
    max_transient_days = int(thresholds.get("confirmation_days", 3))
    dead_cf_pct_max    = float(thresholds.get("non_working_cf_pct_max", 0.5))

    # Get all open MONITORING/HIGH_PRIORITY incidents with a known site
    incidents = conn.execute("""
        SELECT it.incident_id, it.ae_site_name, it.priority, it.fault_type,
               it.detected_at, it.notes, it.full_site_outage
        FROM incident_tracker it
        WHERE it.status   = 'MONITORING'
          AND it.priority IN ('HIGH_PRIORITY', 'BATCH')
          AND it.ae_site_name IS NOT NULL
    """).fetchall()

    if not incidents:
        print("  No open incidents to correlate.")
        return

    suppressed_count = 0
    outage_count = 0

    for inc in incidents:
        ae_site_name = inc["ae_site_name"]

        # Get site inverter stats
        site_stats = conn.execute("""
            SELECT
              COUNT(*) AS total,
              SUM(CASE WHEN last_cf_status IN ('non-working', 'Non-Working')
                       THEN 1 ELSE 0 END) AS affected
            FROM inverter_registry
            WHERE ae_site_name = ?
        """, (ae_site_name,)).fetchone()

        if not site_stats or not site_stats["total"] or site_stats["total"] == 0:
            continue

        total = int(site_stats["total"])
        affected = int(site_stats["affected"] or 0)

        if affected == 0:
            continue

        # Calculate uniform drop percentage from CF data
        cf_row = conn.execute("""
            SELECT AVG(avg_cf_pct) as avg_cf
            FROM cf_daily_summary
            WHERE ae_site_name = ?
              AND report_date::date >= CURRENT_DATE - INTERVAL '7 days'
        """, (ae_site_name,)).fetchone()
        avg_cf = float(cf_row["avg_cf"] or 0) if cf_row else 0

        # Estimate uniform drop: compare affected inverter CF to site average
        inv_cfs = conn.execute("""
            SELECT last_cf_pct
            FROM inverter_registry
            WHERE ae_site_name = ?
              AND last_cf_status IN ('non-working', 'Non-Working')
        """, (ae_site_name,)).fetchall()

        if not inv_cfs:
            continue

        avg_affected_cf = sum(float(r["last_cf_pct"] or 0) for r in inv_cfs) / len(inv_cfs)
        uniform_drop_pct = ((avg_cf - avg_affected_cf) / avg_cf * 100) if avg_cf > 0 else 0

        detected = _parse_dt(inc["detected_at"])
        days_persisted = max(0, (datetime.now() - detected).days) if detected else 0

        classification = classify_site_drop(
            ae_site_name=ae_site_name,
            report_date=report_date,
            inverter_count_affected=affected,
            site_inverter_count=total,
            uniform_drop_pct=uniform_drop_pct,
            days_persisted=days_persisted,
            max_transient_days=max_transient_days,
            affected_avg_cf_pct=avg_affected_cf,
            dead_cf_pct_max=dead_cf_pct_max,
        )

        # A3 audit trail: write every classification to alert_correlation_log
        if not dry_run:
            try:
                conn.execute("""
                    INSERT INTO alert_correlation_log
                        (ae_site_name, report_date, inverter_count_affected,
                         site_inverter_count, uniform_drop_pct, classification,
                         confidence, suppressed, incident_id, basis)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (ae_site_name, report_date, classification)
                    DO UPDATE SET
                        inverter_count_affected = EXCLUDED.inverter_count_affected,
                        uniform_drop_pct = EXCLUDED.uniform_drop_pct,
                        confidence = EXCLUDED.confidence,
                        suppressed = EXCLUDED.suppressed,
                        basis = EXCLUDED.basis
                """, (ae_site_name, report_date, affected, total,
                      round(uniform_drop_pct, 2), classification["classification"],
                      round(classification["confidence"], 4),
                      classification["suppressed"], inc["incident_id"],
                      classification.get("basis", "")))
            except Exception as exc:
                print(f"  [WARN] Could not write correlation audit: {exc}")
                conn.rollback()  # Reset transaction so subsequent queries work

        if classification["classification"] == "site_outage":
            needs_update = (inc["priority"] != "HIGH_PRIORITY"
                            or not inc["full_site_outage"])
            if needs_update:
                outage_count += 1
                print(f"  -> SITE OUTAGE | {ae_site_name[:35]} | "
                      f"{inc['priority']} -> HIGH_PRIORITY | "
                      f"{classification['basis'][:70]}")
                if not dry_run:
                    conn.execute("""
                        UPDATE incident_tracker
                        SET priority         = 'HIGH_PRIORITY',
                            full_site_outage = 1,
                            updated_at       = CURRENT_TIMESTAMP
                        WHERE incident_id = ?
                    """, (inc["incident_id"],))
                    _append_note_once(
                        conn, inc["incident_id"], inc["notes"],
                        f"{_A3_OUTAGE_TAG}: {classification['basis']} "
                        f"— HIGH_PRIORITY, dispatching",
                        marker=_A3_OUTAGE_TAG)
            continue

        if classification["suppressed"] and inc["priority"] == "HIGH_PRIORITY":
            suppressed_count += 1
            print(f"  -> SUPPRESSED | {ae_site_name[:35]} | "
                  f"{classification['classification']} "
                  f"(conf={classification['confidence']:.0%}) | "
                  f"{classification['basis'][:60]}")

            if not dry_run:
                conn.execute("""
                    UPDATE incident_tracker
                    SET priority  = 'BATCH',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE incident_id = ?
                """, (inc["incident_id"],))
                _append_note_once(
                    conn, inc["incident_id"], inc["notes"],
                    f"{_A3_NOTE_PREFIX}{classification['basis']} "
                    f"— downgraded from HIGH_PRIORITY to BATCH",
                    marker="— downgraded from HIGH_PRIORITY to BATCH")

    if not dry_run and (suppressed_count or outage_count):
        conn.commit()
    print(f"  [OK] Correlation check: {suppressed_count} incidents suppressed to BATCH, "
          f"{outage_count} site outage(s) raised to HIGH_PRIORITY.")


# -- Main ----------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description=f"{CONFIG.company_short} O&M -- Triage engine (priority + lifecycle checks)"
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would change without writing to DB")
    parser.add_argument("--check",
                        choices=["priority", "refresh", "batch", "noreply", "closeout", "correlation"],
                        help="Run only one specific check instead of all")
    args = parser.parse_args()

    print("=" * 72)
    print(f"  {CONFIG.company_short} O&M -- Triage Engine  {'[DRY RUN]' if args.dry_run else ''}")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print("=" * 72)

    config = load_config()
    conn   = open_db()

    if not args.check or args.check == "priority":
        classify_new_incidents(conn, config, dry_run=args.dry_run)

    if not args.check or args.check == "refresh":
        refresh_revenue_figures(conn, config, dry_run=args.dry_run)

    if not args.check or args.check == "batch":
        check_batch_timeout(conn, config, dry_run=args.dry_run)

    if not args.check or args.check == "noreply":
        check_vendor_no_reply(conn, config, dry_run=args.dry_run)

    if not args.check or args.check == "closeout":
        check_closeout_conditions(conn, dry_run=args.dry_run)

    if not args.check or args.check == "correlation":
        run_correlation_check(conn, config, dry_run=args.dry_run)

    print_dashboard(conn, config)

    if not args.dry_run:
        save_db(conn)
        print("\n[OK] Triage complete -- database saved.")
    else:
        conn.close()
        print("\n[DRY RUN] -- no changes written.")

if __name__ == "__main__":
    main()
