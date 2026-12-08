#!/usr/bin/env python3
"""
cf_report_lib.py — CF Report: PDF Parsing, Clustering, and Audit
=================================================================
Provides:
- compute_cf_daily_summary(): Compute cf_daily_summary rows from hourly API data
- parse_pdf_report(): Extract inverter data from Solar Portfolio PDF
- classify_inverters(): Cluster by site, classify performance
- generate_audit_csv(): Compare PDF vs API data, write audit CSV
"""

import csv
import structlog
import os
import re
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Optional

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None

from .ae_lib import SITE_NAMES, match_site_name_to_id

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Gemini LLM client (lightweight — reuses sipp-office-manager key)
# ---------------------------------------------------------------------------
_gemini_client = None

def _get_gemini():
    """Lazy-init Gemini client using sipp-office-manager's API key."""
    global _gemini_client
    if _gemini_client is not None:
        return _gemini_client
    try:
        from google import genai
        from google.genai import types as _gtypes
        # Load key from environment or project root .env
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if not api_key:
            # modules/om-manager/lib/ -> up 3 levels = project root
            env_path = os.path.normpath(
                os.path.join(os.path.dirname(__file__), "..", "..", "..", ".env")
            )
            if os.path.exists(env_path):
                with open(env_path) as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("GEMINI_API_KEY="):
                            api_key = line.split("=", 1)[1].strip()
                            break
        if not api_key:
            logger.warning("GEMINI_API_KEY not found — LLM matching disabled")
            return None
        os.environ["GEMINI_API_KEY"] = api_key
        client = genai.Client(api_key=api_key)
        _gemini_client = (client, _gtypes)
        return _gemini_client
    except Exception as exc:
        logger.warning("Gemini init failed: %s", exc)
        return None

def _llm_match_site_inverters(
    pdf_names: list[str],
    api_names: list[str],
    pdf_cfs: list[float],
    api_cfs: list[float],
    site_name: str,
) -> list[tuple[int, int]]:
    """
    Use Gemini to fuzzy-match PDF inverter names to API inverter names.
    Returns list of (pdf_idx, api_idx) pairs.
    """
    if _get_gemini() is None:
        return []

    pdf_lines = "\n".join(
        f"  [{i}] name=\"{n}\" CF={c:.2f}%"
        for i, (n, c) in enumerate(zip(pdf_names, pdf_cfs))
    )
    api_lines = "\n".join(
        f"  [{i}] name=\"{n}\" CF={c:.2f}%"
        for i, (n, c) in enumerate(zip(api_names, api_cfs))
    )

    # Prompt text is tracked config (config/prompts/om_cf_inverter_match_*.md).
    from core.prompts import render
    system = render("om_cf_inverter_match_system")
    user = render("om_cf_inverter_match_user", site_name=site_name,
                  pdf_lines=pdf_lines, api_lines=api_lines)

    try:
        from core.gemini_helper import call_gemini_json
        pairs = call_gemini_json(system, user, retries=1) or []
        result = []
        for p in pairs:
            if p.get("confidence") in ("high", "medium"):
                pi = p.get("pdf_idx")
                ai = p.get("api_idx")
                if isinstance(pi, int) and isinstance(ai, int):
                    result.append((pi, ai))
        return result
    except Exception as exc:
        logger.warning("LLM match failed for %s: %s", site_name, exc)
        return []

# ---------------------------------------------------------------------------
# cf_daily_summary computation from hourly API data
# ---------------------------------------------------------------------------

def compute_cf_daily_summary(
    inverters: list[dict],
    hourly_cf: dict[int, list],
    target_date: str,
    threshold_pct: float = 1.0,
) -> dict[str, dict]:
    """
    Compute cf_daily_summary aggregates from hourly BinData CF data.

    Replicates _compute_sun_hours() logic from 1-parse-alsoEnergy.py exactly:
    - Nighttime hours where ALL inverters return None are excluded
    - Hours with 0-CF inverters (offline during daylight) are included
    - avg_cf_pct = mean of all non-None per-inverter hourly CF values
    - sun_hours  = count of hours where site avg CF > threshold_pct

    Args:
        inverters:    inverter list from ae_lib.discover_inverters()
        hourly_cf:    {hardwareId: [cf_pct|None, ...]} from ae_lib.fetch_hourly_cf()
        target_date:  YYYY-MM-DD string (informational only)
        threshold_pct: min site avg CF% to count as a sun hour (default 1.0)

    Returns:
        {ae_site_name: {avg_cf_pct, max_cf_pct, min_cf_pct,
                        sun_hours, inverter_count,
                        energy_kwh, inverters_reporting}}
    Caller sets source_file and UPSERTs into cf_daily_summary.

    ``inverters_reporting`` is how many of ``inverter_count`` returned at least
    one reading; ``energy_kwh`` is the measured energy of exactly those
    inverters (each hourly CF is kWh/ratedKw*100, so cf*ratedKw/100 inverts it)
    and is None when a reporting inverter has no rated kW — an unknown part
    makes the whole sum unknown, never a smaller known number. avg_cf_pct is a
    mean over the REPORTING inverters only, so multiplying it by the whole
    site's capacity credits a silent inverter with the site average; the
    KPI job reads these two fields to refuse that (unknown is not zero).
    """
    # Group inverters by site
    site_groups: dict[int, list] = defaultdict(list)
    for inv in inverters:
        if inv["hardwareId"] in hourly_cf:
            site_groups[inv["siteId"]].append(inv)

    if not site_groups:
        return {}

    n_bins = max((len(v) for v in hourly_cf.values()), default=0)
    if n_bins == 0:
        return {}

    results: dict[str, dict] = {}

    for site_id, site_invs in site_groups.items():
        all_cf_vals: list[float] = []
        hourly_avgs: list[float] = []

        for h in range(n_bins):
            vals = []
            for inv in site_invs:
                hw_cf = hourly_cf.get(inv["hardwareId"], [])
                v = hw_cf[h] if h < len(hw_cf) else None
                if v is not None:
                    vals.append(v)
            if vals:
                avg = sum(vals) / len(vals)
                hourly_avgs.append(avg)
                all_cf_vals.extend(vals)

        if not all_cf_vals:
            continue

        reporting_invs = [
            inv for inv in site_invs
            if any(v is not None for v in hourly_cf.get(inv["hardwareId"], []))
        ]
        energy_kwh: float | None = 0.0
        for inv in reporting_invs:
            rated = inv.get("ratedKw")
            if not rated or rated <= 0:
                energy_kwh = None
                break
            energy_kwh += sum(
                v for v in hourly_cf.get(inv["hardwareId"], []) if v is not None
            ) * rated / 100.0

        site_name = SITE_NAMES.get(site_id, str(site_id))
        results[site_name] = {
            "energy_kwh":          round(energy_kwh, 2) if energy_kwh is not None else None,
            "inverters_reporting": len(reporting_invs),
            "avg_cf_pct":     sum(all_cf_vals) / len(all_cf_vals),
            "max_cf_pct":     max(all_cf_vals),
            "min_cf_pct":     min(all_cf_vals),
            "sun_hours":      sum(1 for a in hourly_avgs if a > threshold_pct),
            "inverter_count": len(site_invs),
        }

    return results

# Classification thresholds
CF_NONPERFORMING = 0.01    # < 0.01% = Non-Working
CF_UNDERPERFORM_RATIO = 0.75  # < 75% of site avg = Underperforming

# ---------------------------------------------------------------------------
# PDF Parsing
# ---------------------------------------------------------------------------

def parse_pdf_report(pdf_path: str, debug: bool = False) -> list[dict]:
    """
    Parse the Daily Inverter Performance Brief PDF.

    Returns list of dicts:
        {site_name, inverter_name, pdf_cf, site_avg, pdf_status, site_id}
    """
    if fitz is None:
        raise ImportError("pymupdf required: pip install pymupdf")

    doc = fitz.open(pdf_path)
    full_text = ""
    for page in doc:
        full_text += page.get_text()
    doc.close()

    lines = [l.strip() for l in full_text.split("\n") if l.strip()]

    # Filter out metadata/footer lines
    skip_re = [
        r"^Admin User", r"^admin\\@yourdomain.com",
        r"^To:", r"^To ensure", r"^An inverter is flagged",
        r"^\d+/\d+$", r"^https?://", r"^Company Mail",
        r"^\d+/\d+/\d+,\s*\d+:\d+\s*(AM|PM)",
        r"^Site Name$", r"^Inverter ID$", r"^Inverter CF",
        r"^Local Site", r"^Status$",
        r"^Portfolio Report$",
        r"^average\.",
        r"^[A-Z][a-z]+,?\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)",
        r"^\(%\)$", r"^Avg \(%\)$", r"^\(DC\)$",
        r"^capacity$", r"^capacity \(DC\)$",
    ]
    filtered = []
    for line in lines:
        if not any(re.match(p, line) for p in skip_re):
            filtered.append(line)

    if debug:
        print(f"[PDF] {len(filtered)} lines after filtering")

    # Parse: walk lines, detect (number, number, status) triplets
    # Text between triplets is site name + inverter name
    records = []
    status_words = {"normal", "underperforming", "non-performing", "nonperforming", "non-working"}

    current_site = ""
    buffer = []  # accumulates text lines between records

    i = 0
    while i < len(filtered):
        line = filtered[i]

        # Check for status keyword
        if line.lower() in status_words:
            # Look back: buffer should end with ... inv_name, cf_number, avg_number
            # Find the two numbers at the end of buffer
            status = line

            # Extract trailing numbers from buffer
            nums = []
            num_indices = []
            for bi in range(len(buffer) - 1, -1, -1):
                try:
                    val = float(buffer[bi])
                    nums.insert(0, val)
                    num_indices.insert(0, bi)
                except ValueError:
                    break
                if len(nums) == 2:
                    break

            if len(nums) >= 2:
                inv_cf = nums[0]
                site_avg = nums[1]
                # Everything before the numbers is inverter name + site name
                text_parts = buffer[:num_indices[0]]

                # Split text_parts into site name and inverter name
                site, inv_name = _split_site_inverter(text_parts, current_site)
                current_site = site

                records.append({
                    "site_name": site,
                    "inverter_name": inv_name,
                    "pdf_cf": inv_cf,
                    "site_avg": site_avg,
                    "pdf_status": status,
                    "site_id": match_site_name_to_id(_normalize_site_candidate(site)),
                })
            elif len(nums) == 1:
                # Edge case: only CF, no site avg
                inv_cf = nums[0]
                text_parts = buffer[:num_indices[0]]
                site, inv_name = _split_site_inverter(text_parts, current_site)
                current_site = site
                records.append({
                    "site_name": site,
                    "inverter_name": inv_name,
                    "pdf_cf": inv_cf,
                    "site_avg": None,
                    "pdf_status": status,
                    "site_id": match_site_name_to_id(_normalize_site_candidate(site)),
                })

            buffer = []
            i += 1
            continue

        buffer.append(line)
        i += 1

    if debug:
        print(f"[PDF] Parsed {len(records)} records")
        for r in records[:3]:
            print(f"  {r}")

    return records

# Known misspellings / aliases from PDF → canonical form. "corporation" is
# generic; the tenant's own site-name aliases are config (ae-site-config.json
# "pdf_aliases", read by the AlsoEnergy client), not literals here.
def _site_aliases() -> dict:
    from . import ae_lib
    aliases = {"corporation": "corp"}
    aliases.update(getattr(ae_lib, "_SITE_CONFIG", {}).get("pdf_aliases") or {})
    return aliases


_SITE_ALIASES = _site_aliases()

def _normalize_site_candidate(candidate: str) -> str:
    """Normalize a site name candidate for matching against known names."""
    # Replace em-dash, en-dash with space; strip punctuation
    norm = candidate.replace("–", " ").replace("—", " ").replace("-", " ")
    norm = re.sub(r"[^\w\s]", " ", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    # Apply known aliases (case-insensitive whole-word / phrase replacement)
    lower = norm.lower()
    for wrong, right in _SITE_ALIASES.items():
        if wrong in lower:
            # Replace the alias phrase
            lower = lower.replace(wrong, right)
    norm = lower
    return norm.strip()

def _split_site_inverter(text_parts: list[str], prev_site: str) -> tuple[str, str]:
    """Split accumulated text into (site_name, inverter_name).

    Strategy:
    1. Try matching increasingly long prefixes to known site names
    2. Fall back to inverter-keyword detection
    3. Default to prev_site if nothing works
    """
    inv_keywords = ["inverter", "inv ", "inv-", "capacity", "sunny",
                    "sma", "tripower", "peak3", "shp", "sca",
                    "chint", "cps", "string"]

    # Strategy 1: Try matching prefixes to known site names
    # First at line granularity, then at word granularity (for when
    # site name + inverter name are on the same PDF line)
    best_site_end = None
    best_site_id = None
    best_split = "line"  # "line" or "word"

    # 1a: Line-level prefix matching (shortest match that leaves remainder)
    for end in range(1, len(text_parts)):
        candidate = " ".join(text_parts[:end])
        norm = _normalize_site_candidate(candidate)
        sid = match_site_name_to_id(norm)
        if sid is not None:
            site = " ".join(text_parts[:end])
            inv = " ".join(text_parts[end:])
            return site, inv

    # Also try full text_parts (might match but no remainder — skip for line-level)

    # 1b: Word-level prefix matching within ALL text_parts joined
    # This handles: ["City of Entity2 – Service Yard CPS SCA50KT-60/US - Inv 1 cap (DC)"]
    # Use SHORTEST matching prefix (not longest) to avoid consuming inverter name words
    all_words = " ".join(text_parts).split()
    best_word_end = None
    best_word_site_id = None
    for end in range(2, len(all_words) + 1):
        candidate = " ".join(all_words[:end])
        norm = _normalize_site_candidate(candidate)
        sid = match_site_name_to_id(norm)
        if sid is not None:
            # Take the FIRST (shortest) match that leaves words remaining
            if best_word_end is None and end < len(all_words):
                best_word_end = end
                best_word_site_id = sid
                break  # shortest match wins

    if best_word_end is not None:
        site = " ".join(all_words[:best_word_end])
        inv = " ".join(all_words[best_word_end:])
        return site, inv

    # Strategy 2: Inverter-keyword detection
    inv_start = None
    for idx, part in enumerate(text_parts):
        if any(kw in part.lower() for kw in inv_keywords):
            inv_start = idx
            break

    if inv_start is not None and inv_start > 0:
        site = " ".join(text_parts[:inv_start])
        inv = " ".join(text_parts[inv_start:])
    elif inv_start == 0:
        site = prev_site
        inv = " ".join(text_parts)
    elif text_parts:
        if prev_site:
            site = prev_site
            inv = " ".join(text_parts)
        else:
            site = " ".join(text_parts)
            inv = ""
    else:
        site = prev_site
        inv = ""

    return site, inv

# ---------------------------------------------------------------------------
# Inverter Classification (API-based)
# ---------------------------------------------------------------------------

def classify_inverters(
    inverters: list[dict],
    cf_data: dict[int, float],
) -> list[dict]:
    """
    Cluster inverters by site, compute site averages, classify each.

    Classification:
        - Non-Working: CF < 0.01%
        - Underperforming: CF < 75% of site average (25% below peers)
        - Normal: everything else

    Returns list of dicts with added keys:
        site_avg_cf, api_status, site_inv_count
    """
    # Group by site
    site_groups = defaultdict(list)
    for inv in inverters:
        site_groups[inv["siteId"]].append(inv)

    # Compute site averages (excluding unknowns AND non-working). A dead
    # inverter must never drag the comparison bar down — at Harborview the mean
    # over all 7 inverters incl. 3 zeros (22.29) dropped the underperforming
    # threshold so low it masked the Chint inverters PowerTrack flagged.
    site_avgs = {}
    for site_id, invs in site_groups.items():
        cfs = [cf_data.get(inv["hardwareId"]) for inv in invs]
        performing = [c for c in cfs
                      if c is not None and c >= CF_NONPERFORMING]
        if performing:
            site_avgs[site_id] = sum(performing) / len(performing)
        else:
            site_avgs[site_id] = None

    # Classify each inverter
    results = []
    for inv in inverters:
        hw_id = inv["hardwareId"]
        site_id = inv["siteId"]
        cf = cf_data.get(hw_id)
        avg = site_avgs[site_id]
        count = len(site_groups[site_id])

        if cf is None:
            status = "Unknown"
        elif cf < CF_NONPERFORMING:
            status = "Non-Working"
        elif avg and avg > 0 and cf < avg * CF_UNDERPERFORM_RATIO:
            status = "Underperforming"
        else:
            status = "Normal"

        results.append({
            **inv,
            "cf_pct": cf,
            "site_avg_cf": round(avg, 2) if avg is not None else None,
            "api_status": status,
            "site_inv_count": count,
            "site_name": SITE_NAMES.get(site_id, str(site_id)),
        })

    return results

# ---------------------------------------------------------------------------
# Audit CSV Generation
# ---------------------------------------------------------------------------

def _normalize_inv_name(name: str) -> str:
    """Normalize inverter name for fuzzy matching."""
    n = name.lower().strip()
    # Remove common noise words
    for noise in ["capacity (dc)", "(dc)", "capacity", "inv ", "inv-", "inverter"]:
        n = n.replace(noise, " ")
    # Collapse whitespace
    n = re.sub(r"\s+", " ", n).strip()
    return n

def _fuzzy_match_site(
    pdf_invs: list[dict],
    api_invs: list[dict],
) -> list[tuple[int, int]]:
    """
    Stage 1: Fuzzy-match PDF inverter names to API inverter names
    using difflib.SequenceMatcher within a site.

    Returns list of (pdf_idx, api_idx) pairs.
    """
    pairs = []
    used_api = set()

    # Build score matrix
    scored = []
    for pi, pdf in enumerate(pdf_invs):
        pn = _normalize_inv_name(pdf.get("inverter_name", ""))
        for ai, api in enumerate(api_invs):
            an = _normalize_inv_name(api.get("name", ""))
            ratio = SequenceMatcher(None, pn, an).ratio()
            scored.append((ratio, pi, ai))

    # Sort by score descending, greedily assign
    scored.sort(key=lambda x: -x[0])
    for ratio, pi, ai in scored:
        if pi in {p[0] for p in pairs} or ai in used_api:
            continue
        if ratio >= 0.4:  # minimum threshold
            pairs.append((pi, ai))
            used_api.add(ai)

    return pairs

def _cf_match_site(
    pdf_invs: list[dict],
    api_invs: list[dict],
    already_matched_pdf: set[int],
    already_matched_api: set[int],
) -> list[tuple[int, int]]:
    """
    Stage 2: Match remaining inverters by closest CF value.
    """
    pairs = []
    used_api = set(already_matched_api)

    unmatched_pdf = [(i, pdf_invs[i]["pdf_cf"]) for i in range(len(pdf_invs))
                     if i not in already_matched_pdf]
    unmatched_api = [(i, api_invs[i]["cf_pct"]) for i in range(len(api_invs))
                     if i not in used_api]

    if not unmatched_pdf or not unmatched_api:
        return pairs

    # Build cost matrix and greedy-match by smallest CF diff
    scored = []
    for pi, pcf in unmatched_pdf:
        for ai, acf in unmatched_api:
            diff = abs(pcf - acf)
            scored.append((diff, pi, ai))

    scored.sort(key=lambda x: x[0])
    used_pdf = set()
    used_api_new = set()
    for diff, pi, ai in scored:
        if pi in used_pdf or ai in used_api_new:
            continue
        # Only match if CF diff is reasonable (within 10%)
        if diff <= 10.0:
            pairs.append((pi, ai))
            used_pdf.add(pi)
            used_api_new.add(ai)

    return pairs

def _normalize_inv_name_substring(name: str) -> str:
    """Lighter normalization for substring containment matching.

    Unlike _normalize_inv_name (which strips 'inverter', 'inv' etc.),
    this preserves key identifying words — only strips trailing noise
    like 'capacity (DC)', '(DC)', 'capacity'.
    """
    n = name.lower().strip()
    # Remove trailing noise patterns (order matters — longer first)
    for noise in ["capacity (dc)", "(dc)", "capacity"]:
        n = n.replace(noise, " ")
    # Collapse whitespace
    n = re.sub(r"\s+", " ", n).strip()
    return n

def _substring_match_site(
    pdf_invs: list[dict],
    api_invs: list[dict],
    already_matched_pdf: set[int],
    already_matched_api: set[int],
) -> list[tuple[int, int]]:
    """
    Stage 2.5: Bidirectional substring containment matching.

    For unmatched inverters within the same site, check if either
    the normalized PDF name is contained in the normalized API name,
    or vice versa. Since we already know they're from the same site,
    a substring containment is a strong match signal.

    Example:
        PDF: "Array West INVERTER 4.1 capacity (DC)"
        API: "INVERTER 4.1"
        → "inverter 4.1" is contained in the normalized PDF name → MATCH

    Returns list of (pdf_idx, api_idx) pairs.
    """
    MIN_CONTAIN_LEN = 4  # minimum chars for a valid containment match

    pairs = []
    unmatched_pdf = [(i, _normalize_inv_name_substring(pdf_invs[i].get("inverter_name", "")))
                     for i in range(len(pdf_invs)) if i not in already_matched_pdf]
    unmatched_api = [(i, _normalize_inv_name_substring(api_invs[i].get("name", "")))
                     for i in range(len(api_invs)) if i not in already_matched_api]

    if not unmatched_pdf or not unmatched_api:
        return pairs

    # Build containment scores: (containment_ratio, pdf_idx, api_idx)
    scored = []
    for pi, pn in unmatched_pdf:
        for ai, an in unmatched_api:
            # Check bidirectional containment
            contained = False
            contain_len = 0

            if len(an) >= MIN_CONTAIN_LEN and an in pn:
                # API name is fully contained within PDF name
                contained = True
                contain_len = len(an)
            elif len(pn) >= MIN_CONTAIN_LEN and pn in an:
                # PDF name is fully contained within API name
                contained = True
                contain_len = len(pn)

            if contained:
                # Prefer longer containment (more specific match)
                # Use ratio of contained length to longer string as tiebreaker
                longer = max(len(pn), len(an))
                ratio = contain_len / longer if longer > 0 else 0
                scored.append((contain_len, ratio, pi, ai))

    # Sort by containment length descending (prefer more specific matches)
    # Then by ratio descending (prefer tighter matches)
    scored.sort(key=lambda x: (-x[0], -x[1]))

    used_pdf = set()
    used_api = set()
    for contain_len, ratio, pi, ai in scored:
        if pi in used_pdf or ai in used_api:
            continue
        pairs.append((pi, ai))
        used_pdf.add(pi)
        used_api.add(ai)

    return pairs

def _llm_match_site(
    pdf_invs: list[dict],
    api_invs: list[dict],
    already_matched_pdf: set[int],
    already_matched_api: set[int],
    site_name: str,
) -> list[tuple[int, int]]:
    """
    Stage 3: Use Gemini LLM to match remaining unmatched inverters.
    """
    unmatched_pdf = [i for i in range(len(pdf_invs))
                     if i not in already_matched_pdf]
    unmatched_api = [i for i in range(len(api_invs))
                     if i not in already_matched_api]

    if not unmatched_pdf or not unmatched_api:
        return []

    # Build sublists for LLM
    pdf_names = [pdf_invs[i].get("inverter_name", "") for i in unmatched_pdf]
    pdf_cfs = [pdf_invs[i].get("pdf_cf", 0) for i in unmatched_pdf]
    api_names = [api_invs[i].get("name", "") for i in unmatched_api]
    api_cfs = [api_invs[i].get("cf_pct", 0) for i in unmatched_api]

    raw_pairs = _llm_match_site_inverters(
        pdf_names, api_names, pdf_cfs, api_cfs, site_name
    )

    # Map back to original indices
    return [
        (unmatched_pdf[pi], unmatched_api[ai])
        for pi, ai in raw_pairs
        if pi < len(unmatched_pdf) and ai < len(unmatched_api)
    ]

def generate_audit_csv(
    pdf_records: list[dict],
    api_classified: list[dict],
    cf_data: dict[int, float],
    target_date: str,
    output_path: str,
) -> str:
    """
    Generate audit CSV comparing PDF report values vs API-calculated values.

    Uses 4-stage matching per site:
        1. difflib fuzzy name matching
        2. Bidirectional substring containment matching
        3. CF-value greedy alignment
        4. Gemini LLM semantic matching (remaining unmatched)

    CSV headers:
        Site_Name, Inverter_Name, HW_ID, Site_ID,
        PDF_CF_%, API_CF_%, Site_Avg_PDF_%, Site_Avg_API_%,
        PDF_Status, API_Status, CF_Diff_%, Status_Match, Match_Method

    Returns the output path.
    """
    api_by_site = defaultdict(list)
    for inv in api_classified:
        api_by_site[inv["siteId"]].append(inv)

    pdf_by_site = defaultdict(list)
    for rec in pdf_records:
        sid = rec.get("site_id")
        if sid:
            pdf_by_site[sid].append(rec)

    all_site_ids = sorted(set(list(pdf_by_site.keys()) + list(api_by_site.keys())))

    stage1_total = 0
    stage2_total = 0
    stage25_total = 0
    stage3_total = 0

    rows = []
    for site_id in all_site_ids:
        site_name = SITE_NAMES.get(site_id, f"Site {site_id}")
        pdf_invs = pdf_by_site.get(site_id, [])
        api_invs = api_by_site.get(site_id, [])

        if not pdf_invs or not api_invs:
            # Site only in one source — emit unmatched rows
            for pdf_rec in pdf_invs:
                rows.append(_make_row(site_name, site_id, pdf_rec, None, "pdf_only", target_date))
            for api_rec in api_invs:
                rows.append(_make_row(site_name, site_id, None, api_rec, "api_only", target_date))
            continue

        # Stage 1: Fuzzy name match (difflib)
        pairs1 = _fuzzy_match_site(pdf_invs, api_invs)
        matched_pdf = {p[0] for p in pairs1}
        matched_api = {p[1] for p in pairs1}
        stage1_total += len(pairs1)

        # Stage 2: Substring containment match for remaining
        pairs25 = _substring_match_site(pdf_invs, api_invs, matched_pdf, matched_api)
        matched_pdf |= {p[0] for p in pairs25}
        matched_api |= {p[1] for p in pairs25}
        stage25_total += len(pairs25)

        # Stage 3: CF-value match for remaining
        pairs2 = _cf_match_site(pdf_invs, api_invs, matched_pdf, matched_api)
        matched_pdf |= {p[0] for p in pairs2}
        matched_api |= {p[1] for p in pairs2}
        stage2_total += len(pairs2)

        # Stage 3: LLM match for remaining (only if >1 unmatched on each side)
        remaining_pdf = len(pdf_invs) - len(matched_pdf)
        remaining_api = len(api_invs) - len(matched_api)
        pairs3 = []
        if remaining_pdf > 0 and remaining_api > 0:
            pairs3 = _llm_match_site(
                pdf_invs, api_invs, matched_pdf, matched_api, site_name
            )
            matched_pdf |= {p[0] for p in pairs3}
            matched_api |= {p[1] for p in pairs3}
            stage3_total += len(pairs3)

        # Emit matched pairs
        for pi, ai in pairs1:
            rows.append(_make_row(site_name, site_id, pdf_invs[pi], api_invs[ai], "fuzzy_name", target_date))
        for pi, ai in pairs25:
            rows.append(_make_row(site_name, site_id, pdf_invs[pi], api_invs[ai], "substring", target_date))
        for pi, ai in pairs2:
            rows.append(_make_row(site_name, site_id, pdf_invs[pi], api_invs[ai], "cf_value", target_date))
        for pi, ai in pairs3:
            rows.append(_make_row(site_name, site_id, pdf_invs[pi], api_invs[ai], "llm", target_date))

        # Emit unmatched PDF records
        for i, pdf_rec in enumerate(pdf_invs):
            if i not in matched_pdf:
                rows.append(_make_row(site_name, site_id, pdf_rec, None, "pdf_unmatched", target_date))

        # Emit unmatched API records
        for i, api_rec in enumerate(api_invs):
            if i not in matched_api:
                rows.append(_make_row(site_name, site_id, None, api_rec, "api_unmatched", target_date))

    print(f"\n  Matching: fuzzy_name={stage1_total}, cf_value={stage2_total}, substring={stage25_total}, llm={stage3_total}")

    if not rows:
        print("No audit data to write.")
        return output_path

    fieldnames = list(rows[0].keys())
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"\nAudit CSV saved: {output_path} ({len(rows)} rows)")
    return output_path

def _make_row(
    site_name: str,
    site_id: int,
    pdf_rec: Optional[dict],
    api_rec: Optional[dict],
    method: str,
    target_date: str,
) -> dict:
    """Build a single audit CSV row from matched PDF + API records."""
    pdf_cf = pdf_rec["pdf_cf"] if pdf_rec else None
    api_cf = api_rec["cf_pct"] if api_rec else None
    pdf_avg = pdf_rec["site_avg"] if pdf_rec else None
    api_avg = api_rec["site_avg_cf"] if api_rec else None
    pdf_status = pdf_rec["pdf_status"] if pdf_rec else ""
    api_status = api_rec["api_status"] if api_rec else ""
    inv_name = pdf_rec["inverter_name"] if pdf_rec else (api_rec.get("name", "") if api_rec else "")
    hw_id = api_rec["hardwareId"] if api_rec else ""

    cf_diff = None
    if pdf_cf is not None and api_cf is not None:
        cf_diff = round(api_cf - pdf_cf, 2)

    status_match = ""
    if pdf_status and api_status:
        ps = pdf_status.lower().strip()
        als = api_status.lower().strip()
        if ps == "normal" and als == "normal":
            status_match = "YES"
        elif ps == "underperforming" and als == "underperforming":
            status_match = "YES"
        elif ps in ("non-working", "non-performing", "nonperforming") and als == "non-working":
            status_match = "YES"
        else:
            status_match = "NO"

    return {
        "Site_Name": site_name,
        "PDF_Inverter_Name": pdf_rec["inverter_name"] if pdf_rec else "",
        "API_Inverter_Name": api_rec.get("name", "") if api_rec else "",
        "HW_ID": hw_id,
        "Site_ID": site_id or "",
        "PDF_CF_pct": round(pdf_cf, 2) if pdf_cf is not None else "",
        "API_CF_pct": round(api_cf, 2) if api_cf is not None else "",
        "Site_Avg_PDF_pct": round(pdf_avg, 2) if pdf_avg is not None else "",
        "Site_Avg_API_pct": round(api_avg, 2) if api_avg is not None else "",
        "PDF_Status": pdf_status,
        "API_Status": api_status,
        "CF_Diff_pct": cf_diff if cf_diff is not None else "",
        "Status_Match": status_match,
        "Match_Method": method,
        "Date": target_date,
    }

# ---------------------------------------------------------------------------
# Print audit summary
# ---------------------------------------------------------------------------

def print_audit_summary(rows: list[dict]) -> None:
    """Print a summary of the audit comparison."""
    total = len(rows)
    matched = sum(1 for r in rows if r.get("Status_Match") == "YES")
    mismatched = sum(1 for r in rows if r.get("Status_Match") == "NO")
    no_pdf = sum(1 for r in rows if r.get("PDF_CF_pct") == "")
    no_api = sum(1 for r in rows if r.get("API_CF_pct") == "")

    print(f"\n{'='*70}")
    print("AUDIT SUMMARY")
    print(f"{'='*70}")
    print(f"  Total rows:       {total}")
    print(f"  Status match:     {matched}")
    print(f"  Status mismatch:  {mismatched}")
    print(f"  Missing PDF data: {no_pdf}")
    print(f"  Missing API data: {no_api}")

    # Show mismatches
    mismatches = [r for r in rows if r.get("Status_Match") == "NO"]
    if mismatches:
        print("\n  MISMATCHES:")
        for r in mismatches:
            print(f"    {r['Site_Name']} | PDF: {r['PDF_Inverter_Name'][:35]} | "
                  f"API: {r['API_Inverter_Name'][:35]} | "
                  f"PDF: {r['PDF_Status']} API: {r['API_Status']} | "
                  f"PDF_CF: {r['PDF_CF_pct']}% API_CF: {r['API_CF_pct']}%")

    print(f"{'='*70}")
