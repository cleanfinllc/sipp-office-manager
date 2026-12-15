"""
3_dispatch.py -- Gmail dispatch engine for O&M incidents.

Reads triage output from incident_tracker and handles all outbound emails:

  1. INITIAL DISPATCH   -- Drafts first contact email to O&M vendor for
                           HIGH_PRIORITY MONITORING incidents.
  2. BATCH SUMMARY      -- Sends a summary email to admin listing all BATCH
                           (monitoring) and BATCH_QUEUE (timed-out) incidents.
  3. ESCALATION DRAFT   -- Drafts vendor no-reply escalation (flagged by 2_triage.py,
                           escalation_draft_created = -1).
  4. MANUAL DISPATCH    -- Force-dispatch specific BATCH/BATCH_QUEUE incidents by ID,
                           promoting them to HIGH_PRIORITY before dispatching.

Email governance (2026-12-08): vendor-facing email is SENT or DRAFTED according
to company-profile.json -> outbound_email.delivery.om_vendor ("send" | "draft",
default "draft"; core/outbound_mail.py). Under "send" a visit the dispatch
reviewer FLAGS is still held as a draft for a human. Every vendor email carries
the outbound From and signature. Internal mail to the admin always sends.

Usage:
  python scripts\\3_dispatch.py                         # all pending dispatches
  python scripts\\3_dispatch.py --dry-run               # preview, no Gmail calls
  python scripts\\3_dispatch.py --type hp               # HIGH_PRIORITY only
  python scripts\\3_dispatch.py --type batch            # batch summary only
  python scripts\\3_dispatch.py --type escalation       # escalation drafts only
  python scripts\\3_dispatch.py --dispatch-incident 32  # force-dispatch BATCH item
  python scripts\\3_dispatch.py --dispatch-incident 32,33,34
"""

import sys
import os
import json
from typing import Optional
import argparse
import base64
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

def _parse_dt(dt_str) -> datetime | None:
    """Parse an ISO datetime string from the DB, stripping any timezone info so it
    stays naive and comparable with datetime.now() regardless of whether the column
    was written with or without a UTC offset."""
    if not dt_str:
        return None
    dt = datetime.fromisoformat(str(dt_str))
    return dt.replace(tzinfo=None) if dt.tzinfo else dt

def get_header(msg: dict, name: str) -> str:
    headers = msg.get("payload", {}).get("headers", [])
    name_lower = name.lower()
    for h in headers:
        if h.get("name", "").lower() == name_lower:
            return h.get("value", "")
    return ""

_LOG_FILE = None  # set in main() via _setup_dispatch_log()

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
OM_ROOT      = os.path.dirname(SCRIPT_DIR)
PROJECT_ROOT = os.path.dirname(os.path.dirname(OM_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, PROJECT_ROOT)

# Optional LLM helper. The file is ``llm-helper.py`` (hyphen), which ``import
# llm_helper`` can never find — that import always failed and every LLM tier
# below was silently dead. Loaded by path now; the loader logs which path is on.
from core.script_loader import try_load_script  # noqa: E402
_oh = try_load_script(os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm-helper.py"),
                      "llm_helper", what="O&M LLM helper")
_LLM_OK = _oh is not None

# An LLM tier that GUESSES AN IDENTITY (which site, which inverter's ticket) is
# off unless SIPP_OM_LLM_IDENTITY_TIERS=1. These tiers were dead code for the
# life of the project (the helper import could never resolve), so switching the
# import on also switched on, unmeasured, a model choosing which vendor a ticket
# dispatches to and which open ticket a new fault merges into. The deterministic
# tiers are unchanged; an unmatched name stays visibly unmatched.
_LLM_IDENTITY = _LLM_OK and os.environ.get("SIPP_OM_LLM_IDENTITY_TIERS", "") == "1"

from core.gemini_helper import call_gemini_text
from core.prompts import render as render_prompt
from core.db_items import DraftPendingError, deliver_once
from core.outbound_mail import contact_address, outbound_settings
from core.mail_text import vendor_for_sender, vendor_identity
from core.run_health import RunHealth
from core.site_resolver import resolve_site as _core_resolve_site

#: Per-run record of what did not happen. A dispatch run that created no drafts
#: used to exit 0 unless it was a forced dispatch; every failure feeds this now
#: and ``_exit_code`` turns it into the process exit status.
HEALTH = RunHealth("om_dispatch")

# Load business config
from db.connection import get_connection
from core.config_loader import get_config, module_config_path
CONFIG = get_config()
FROM_EMAIL = CONFIG.admin_email
COMPANY_NAME = CONFIG.company_name
COMPANY_ADDRESS = CONFIG.company_address
ADMIN_NAME = CONFIG.admin_name


def _vendor_contact_block() -> str:
    """Who the vendor replies to: the outbound address (operations mailbox)."""
    return f"Contact: {contact_address(FROM_EMAIL)}\n{COMPANY_NAME} | {COMPANY_ADDRESS}"


def _vendor_signoff() -> str:
    """The closing line. The configured signature is appended by deliver_once;
    without one, the legacy personal sign-off stands."""
    if outbound_settings().signature:
        return "Thank you,"
    return f"Thank you,\n{ADMIN_NAME}\n{COMPANY_NAME}"


def _om_vendor_how(review=None) -> str:
    """``send`` when config says so and the reviewer did not FLAG the visit."""
    if not outbound_settings().sends("om_vendor"):
        return "draft"
    if review is not None and not review.get("ok", True):
        return "draft"          # a flagged visit waits for a human
    return "send"

# Load module-specific config (email, tasks, thresholds) from om-config.json
with open(module_config_path("om-manager", "om-config.json"), encoding="utf-8") as _f:
    OM_CONFIG = json.load(_f)

# Sites config for physical site address lookup (keyed by monitoring_system_name == ae_site_name)
_SITES_BY_AE_NAME: dict | None = None

def _load_sites_by_ae_name() -> dict:
    global _SITES_BY_AE_NAME
    if _SITES_BY_AE_NAME is None:
        try:
            from core.config_loader import config_path
            sites_path = config_path("sites.json")
            with open(sites_path, encoding="utf-8") as _sf:
                _data = json.load(_sf)
            _SITES_BY_AE_NAME = {
                s["monitoring_system_name"]: s
                for s in _data.get("sites", [])
            }
        except Exception:
            _SITES_BY_AE_NAME = {}
    return _SITES_BY_AE_NAME

def _get_site_address(ae_site_name: str) -> str:
    return _load_sites_by_ae_name().get(ae_site_name, {}).get("site_address", "")

# -- Log helpers ---------------------------------------------------------------

def _setup_dispatch_log(config) -> str:
    logs_dir = os.path.join(OM_ROOT, config.get("paths", {}).get("logs_dir", "logs"))
    os.makedirs(logs_dir, exist_ok=True)
    log_path = os.path.join(logs_dir,
                            f"{datetime.now().strftime('%Y-%m-%d')}_dispatch.log")
    return log_path

def _read_log(log_path: str) -> str:
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return "(log unavailable)"

def _send_admin_html_email(gmail, to: str, subject: str, plain_body: str,
                           html_body: str = None, log_content: str = None,
                           thread_id=None):
    """Send a styled HTML email to admin (AP Checker format) with optional run log."""
    # Build run log section (grey box, matching AP Checker)
    log_section = ""
    if log_content:
        log_section = f"""
        <h3>Run Log</h3>
        <pre style="background:#f8f8f8;padding:12px;border:1px solid #ddd;font-size:11px;
                    font-family:monospace;white-space:pre-wrap;max-height:500px;overflow-y:auto">{log_content}</pre>"""

    # If no custom HTML provided, wrap plain body in a simple styled page
    if not html_body:
        import html as _html_mod
        escaped = _html_mod.escape(plain_body)
        html_body = (
            '<html><body style="font-family:Arial,sans-serif;font-size:14px;color:#222">'
            f'<pre style="white-space:pre-wrap;font-family:inherit;font-size:13px">'
            f'{escaped}</pre></body></html>'
        )

    # Inject log section before closing </body></html>
    if log_section and "</body>" in html_body:
        html_body = html_body.replace("</body>", f"{log_section}\n    </body>")

    # Backlog W3.5: send through the provider-neutral MailProvider interface.
    # send_message applies internal_subject() (internal admin mail carries the
    # platform prefix).
    #
    # W9.3: this used to stop at `send_message(to, subject, plain_body)`, with a
    # comment calling the dropped HTML "intentionally not reproduced" — so a
    # function named _send_admin_html_email built a styled page, injected the run
    # log into it, and mailed none of it. Same regression as cash-management and
    # run-pipeline, and it outlived both because the protocol had no html_body
    # to pass. It does now.
    message_id = gmail.send_message(to, subject, plain_body, html_body=html_body)
    return message_id, None

# -- DB helpers ----------------------------------------------------------------

def open_db():
    return get_connection("om")

def save_db(conn):
    conn.commit()
    conn.close()

# -- Gmail auth ----------------------------------------------------------------

def get_services(config):
    """Build and return a MailProvider (backlog W3.5)."""
    from core.providers.mail import get_mail_provider
    # purpose="om" is the whole request: the factory resolves the O&M mailbox
    # (tenant.json mail_mailboxes) and, on Gmail, the O&M token that selects it.
    # The provider itself comes from tenant.json -> mail_provider (one backend
    # per deployment, backlog W9).
    return get_mail_provider(purpose="om")

# -- Vendor resolution ---------------------------------------------------------

def _resolve_incident_site_id(conn, incident) -> Optional[int]:
    """
    When incident.site_id is NULL, resolve it from the AE site name:
      Tier 1: exact (case-insensitive) match against inverter_registry.ae_site_name
      Tier 2: core.site_resolver — a substring match that names exactly ONE site
      Tier 3: Gemini choosing among the registry's own names
      Tier 4: ae-site-map.json (meter-only alerts, sites with no inverters)
    Backfills ``site_id`` ONLY and returns it, or None if unresolvable. The
    ticket's ``ae_site_name`` is what monitoring called the site and is never
    rewritten with a guess. The old tier 2 accepted a difflib ratio of 0.55 and
    overwrote the name with the winner; a wrong site then carried the wrong
    name and address to a real vendor.
    """
    ae_name = (incident["ae_site_name"] or "").strip()
    if not ae_name:
        return None

    # Fetch all known AE site names and their site_ids from inverter_registry
    rows = conn.execute(
        "SELECT DISTINCT ae_site_name, site_id FROM inverter_registry "
        "WHERE ae_site_name IS NOT NULL"
    ).fetchall()

    known_names = [r["ae_site_name"] for r in rows]
    name_to_site_id = {r["ae_site_name"]: r["site_id"] for r in rows}

    # --- Tier 1: exact (case-insensitive) against inverter_registry ---
    for name in known_names:
        if name.strip().lower() == ae_name.lower():
            resolved = name_to_site_id[name]
            _backfill_site_id(conn, incident["incident_id"], resolved)
            return resolved

    # --- Tier 2: unique match through the shared resolver ---
    site_id, site_name = _core_resolve_site(conn, ae_name)
    if site_id:
        print(f"  [resolve] {ae_name!r} -> {site_name!r} (unique match)")
        _backfill_site_id(conn, incident["incident_id"], site_id)
        return site_id

    # --- Tier 3: Gemini semantic against inverter_registry ---
    if _LLM_IDENTITY and known_names:
        try:
            matched = _oh.resolve_site_name(ae_name, known_names)
            if matched and matched in name_to_site_id:
                resolved = name_to_site_id[matched]
                print(f"  [resolve] Gemini matched {ae_name!r} -> {matched!r}")
                _backfill_site_id(conn, incident["incident_id"], resolved)
                return resolved
        except Exception:
            pass

    # --- Tier 4: ae-site-map.json direct lookup ---
    # Handles meter-only alerts and any site not registered in inverter_registry
    # (new sites, sub-sites with only monitoring devices, production meters, etc.)
    try:
        ae_map_path = module_config_path("om-manager", "ae-site-map.json")
        if not os.path.exists(ae_map_path):
            raise FileNotFoundError(f"{ae_map_path} not present")
        with open(ae_map_path, encoding="utf-8") as _f:
            _ae_data = json.load(_f)
        site_to_llc = _ae_data.get("site_to_llc", {})

        # Exact match first
        project_co = site_to_llc.get(ae_name)
        if not project_co:
            # Case-insensitive fallback
            ae_name_lower = ae_name.lower()
            for k, v in site_to_llc.items():
                if k.lower() == ae_name_lower:
                    project_co = v
                    break

        if project_co:
            row = conn.execute(
                "SELECT site_id FROM site_registry WHERE project_co=?", (project_co,)
            ).fetchone()
            if row:
                resolved = dict(row)["site_id"]
                print(f"  [resolve] ae-site-map matched {ae_name!r} -> "
                      f"LLC {project_co!r} (site_id={resolved})")
                _backfill_site_id(conn, incident["incident_id"], resolved)
                return resolved
    except FileNotFoundError:
        pass            # an optional lookup; absence is not an error
    except Exception as _e:
        print(f"  [resolve] ae-site-map lookup failed: {_e}")

    print(f"  [resolve] no site_id match for ae_site_name={ae_name!r}")
    return None

def _backfill_site_id(conn, incident_id, site_id, *_ignored):
    """Record the resolved site_id. Never touches ae_site_name."""
    conn.execute(
        "UPDATE incident_tracker SET site_id=? WHERE incident_id=? AND site_id IS NULL",
        (site_id, incident_id)
    )

def find_vendor_for_incident(conn, incident):
    """
    Find best dispatch vendor for this incident.
    Priority: primary O&M vendor for site -> any O&M vendor for site -> any vendor for LLC.
    If site_id is NULL, attempts fuzzy/LLM resolution first and backfills.
    Returns vendor row or None.
    """
    # A ticket can arrive with its vendor already decided — PM work orders carry
    # the contractor from pm_schedule.assigned_to, and vendor-reported issues are
    # routed by specialty at intake. Site-based lookup would override that with
    # the site's general O&M vendor and send panel washing to the inverter crew.
    preset = incident["vendor_id"] if "vendor_id" in incident.keys() else None
    if preset:
        row = conn.execute(
            "SELECT * FROM vendor_contacts WHERE vendor_id = ? "
            "AND dispatch_email IS NOT NULL AND dispatch_email != ''",
            (preset,)).fetchone()
        if row:
            return row

    site_id = incident["site_id"]
    if not site_id:
        site_id = _resolve_incident_site_id(conn, incident)
    if not site_id:
        return None

    # Non-generation work routes by TRADE, and only by trade.
    #
    # work_category has always mapped to vendor_contacts.specialty on paper;
    # nothing enforced it here. So when intake left vendor_id NULL the tiers
    # below happily handed a wasp nest to the site's general O&M contractor —
    # the same wrong answer intake used to produce, arrived at a different way.
    # Returning None instead leaves the ticket unassigned for a human, which is
    # the honest outcome when the portfolio has no vendor of that trade at that
    # site. A ticket sent to the wrong trade is worse than one a human places.
    category = incident["work_category"] if "work_category" in incident.keys() else None
    if category:
        return conn.execute("""
            SELECT vc.*
            FROM vendor_contacts vc
            JOIN vendor_site_assignments vsa ON vc.vendor_id = vsa.vendor_id
            WHERE vsa.site_id       = ?
              AND vc.specialty      = ?
              AND vc.dispatch_email IS NOT NULL
              AND vc.dispatch_email != ''
            ORDER BY vsa.primary_vendor DESC, vc.vendor_id
            LIMIT 1
        """, (site_id, category)).fetchone()

    # Primary O&M vendor for this specific site
    vendor = conn.execute("""
        SELECT vc.*
        FROM vendor_contacts vc
        JOIN vendor_site_assignments vsa ON vc.vendor_id = vsa.vendor_id
        WHERE vsa.site_id       = ?
          AND vsa.primary_vendor = 1
          AND vc.dispatch_email IS NOT NULL
          AND vc.dispatch_email != ''
        LIMIT 1
    """, (site_id,)).fetchone()
    if vendor:
        return vendor

    # Any O&M/Service vendor assigned to this site
    vendor = conn.execute("""
        SELECT vc.*
        FROM vendor_contacts vc
        JOIN vendor_site_assignments vsa ON vc.vendor_id = vsa.vendor_id
        WHERE vsa.site_id      = ?
          AND vc.specialty     IN ('O&M/Service', 'O&M / Service',
                                   'Preventative Maintenance')
          AND vc.dispatch_email IS NOT NULL
          AND vc.dispatch_email != ''
        LIMIT 1
    """, (site_id,)).fetchone()
    if vendor:
        return vendor

    # Fallback: any vendor assigned to this site with a dispatch email
    vendor = conn.execute("""
        SELECT vc.*
        FROM vendor_contacts vc
        JOIN vendor_site_assignments vsa ON vc.vendor_id = vsa.vendor_id
        WHERE vsa.site_id      = ?
          AND vc.dispatch_email IS NOT NULL
          AND vc.dispatch_email != ''
        LIMIT 1
    """, (site_id,)).fetchone()
    return vendor

def get_site_details(conn, incident):
    """Return (site_registry row, inverter_registry row) for context."""
    site_id = incident["site_id"]
    if not site_id:
        site_id = _resolve_incident_site_id(conn, incident)

    site = conn.execute(
        "SELECT * FROM site_registry WHERE site_id=?",
        (site_id,)
    ).fetchone() if site_id else None

    inv = conn.execute(
        "SELECT * FROM inverter_registry WHERE inverter_id=?",
        (incident["inverter_id"],)
    ).fetchone() if incident["inverter_id"] else None

    return site, inv

# -- Email composition ---------------------------------------------------------

def _subject_prefix(config):
    mode = config.get("mode", "test")
    if mode == "test":
        return config["email"].get("test_subject_prefix", "[TEST] ")
    return ""

def vendor_dispatch_subject(prefix, site_name, unit_word, fault, detected, tkt_ref):
    """The subject a VENDOR sees. Deliberately carries no internal prefix.

    Extracted so the rule can be tested on the rendered string. The guard it
    replaces asserted only that this line did not *call* `internal_subject()`,
    which a hardcoded `"SIPP | "` literal satisfied perfectly — so the literal
    sat here for months and went out on every real dispatch draft, which is
    exactly what CLAUDE.md says must never happen. Found by reading an actual
    draft (2026-08-11), not by any test.

    `prefix` is `_subject_prefix(config)`: `"[TEST] "` in test mode, empty in
    production. That is a run-mode marker, not the internal-routing prefix.
    """
    return (f"{prefix}O&M Dispatch — {site_name} — "
            f"{unit_word} — {fault} [{detected}] [{tkt_ref}]")


def _llm_opening(device_name, fault_type, site_name, config):
    """
    Use Gemini to draft a one-sentence opening line for dispatch email.
    Falls back to a keyword-based template if Gemini is unavailable.
    """
    # --- Keyword fallback (fast, no LLM needed for clear cases) ---
    d = (device_name or "").lower()
    f = (fault_type  or "fault").lower()

    if any(k in d for k in ["ups", "uninterruptible", "smart ups"]):
        device_label = "UPS"
    elif any(k in d for k in ["meter", "production meter", "acuvim"]):
        device_label = "production meter"
    elif any(k in d for k in ["combiner", "string"]):
        device_label = "combiner/string combiner"
    elif any(k in d for k in ["inverter", "inv ", "sunny", "solaredge", "sma", "fronius", "enphase"]):
        device_label = "inverter"
    elif any(k in d for k in ["battery", "storage", "bess"]):
        device_label = "battery storage system"
    elif any(k in d for k in ["tracker", "actuator"]):
        device_label = "solar tracker"
    else:
        device_label = None   # try LLM

    if device_label:
        article = "an" if device_label[0] in "aeiou" else "a"
        return (f"We are reaching out regarding {article} {device_label} {f} "
                f"at one of our {COMPANY_NAME} solar sites.")

    # --- Gemini path for ambiguous device names ---
    try:
        # Prompt text is tracked config (config/prompts/om_dispatch_opening_*.md).
        system = render_prompt("om_dispatch_opening_system")
        user   = render_prompt("om_dispatch_opening_user", device_name=device_name,
                               fault_type=fault_type, site_name=site_name)
        sentence = call_gemini_text(system, user)
        if sentence:
            sentence = sentence.strip().split("\n")[0].strip()
            if sentence and len(sentence) > 20:
                return sentence
    except Exception:
        pass

    return (f"We are reaching out regarding a fault at one of our "
            f"{COMPANY_NAME} solar sites.")

def _field(inc, key):
    try:
        return inc[key]
    except (KeyError, IndexError, TypeError):
        return None


def _site_key(inc):
    """The site a visit is scoped to: site_id (the LLC) when known, else the name.

    site_id is the LLC, so Fairhaven's Civic Annex and Well House share one —
    they are minutes apart and served by the same crew, and each item still
    names its own location in the vendor email.
    """
    sid = _field(inc, "site_id")
    return ("site", sid) if sid else ("name", (_field(inc, "ae_site_name") or "").strip().lower())


def _visit_key(inc, vendor_id):
    """One open visit per (site, vendor) — the unit a truck roll is paid in.

    Replaces the (site, fault_type, detected_day) key, which only grouped
    tickets dispatched in the SAME run with the SAME fault text on the SAME
    detection day. Measured 2026-10-01: Pine Hollow inverters 2.7 and 2.8 — same
    site, same vendor, same symptom, same run — went out as two drafts because
    one carried an AlsoEnergy alert code and the other "Underperforming", and
    they were detected two months apart.
    """
    return (_site_key(inc), vendor_id)


def _sibling_block(siblings, primary=None) -> str:
    """Extra affected units, rendered under the primary inverter line.

    A visit now spans faults and locations, so an item names its own location
    and fault whenever they differ from the primary's — otherwise the vendor
    would read every unit as having the primary's fault at the primary's site.
    """
    if not siblings:
        return ""
    p_site = (_field(primary, "ae_site_name") or "") if primary else ""
    p_fault = (_field(primary, "fault_type") or "") if primary else ""
    def _label(i):
        name = i["ae_inverter_name"]
        if (name or "").strip().upper() == "SITE":
            # Site-level work: the device column says nothing, so name the job.
            return f"{i['fault_type']} (TKT-{i['incident_id']:05d})"
        extra = []
        if primary and (i["ae_site_name"] or "") != p_site:
            extra.append(f"at {i['ae_site_name']}")
        if primary and (i["fault_type"] or "") != p_fault:
            extra.append(f"{i['fault_type']}")
        return f"{name} — {', '.join(extra)}" if extra else name
    lines = "".join(f"\n                {_label(i)}" for i in siblings)
    return (f"\nAlso included:  (same site — one visit should cover all)"
            f"{lines}")


def compose_dispatch_email(incident, vendor, site, inv, config, site_kw_dc=None,
                           siblings=None):
    """Build initial dispatch email to O&M vendor.

    `siblings` are other incidents at the same site with the same fault on the
    same day. One truck roll covers them all, so they are listed in a single
    dispatch instead of generating a separate vendor email per inverter.
    """
    prefix   = _subject_prefix(config)
    site_name = incident["ae_site_name"]
    inv_name  = incident["ae_inverter_name"]
    fault     = incident["fault_type"] or "Fault"
    details   = incident["fault_details"] or ""
    detected  = str(incident["detected_at"])[:10] if incident["detected_at"] else "Unknown"
    priority  = incident["priority"] or "HIGH_PRIORITY"

    siblings = siblings or []
    tkt_ref = f"TKT-{incident['incident_id']:05d}"
    if siblings:
        all_refs = ", ".join(
            f"TKT-{i['incident_id']:05d}" for i in [incident] + list(siblings))
        members = [incident] + list(siblings)
        site_level = all((i["ae_inverter_name"] or "").strip().upper() == "SITE"
                         for i in members)
        unit_word = (f"{len(members)} items" if site_level
                     else f"{len(members)} units")
        faults = {(m["fault_type"] or "") for m in members}
        subject = vendor_dispatch_subject(
            prefix, site_name, unit_word,
            fault if len(faults) == 1 else "multiple issues", detected, tkt_ref)
    else:
        all_refs = tkt_ref
        subject = vendor_dispatch_subject(prefix, site_name, inv_name,
                                          fault, detected, tkt_ref)

    # Build model/kW string
    inv_detail = ""
    if inv:
        parts = []
        if inv["model_string"]:
            parts.append(inv["model_string"])
        if inv["rated_kw"]:
            parts.append(f"{inv['rated_kw']:.0f} kW")
        if parts:
            inv_detail = f" ({', '.join(parts)})"

    # LLC + system context
    project_co = site["project_co"] if site else CONFIG.default_llc_name
    # Use physical-site sum (site_kw_dc) if provided; fall back to LLC total as last resort
    if site_kw_dc is not None:
        system_kw = f"{site_kw_dc:.0f}"
    elif site and site["system_kw_dc"]:
        system_kw = f"{site['system_kw_dc']:.0f}"
    else:
        system_kw = "--"
    site_address = _get_site_address(site_name)

    contact_name = vendor["contact_name"] or "Team" if vendor else "Team"
    salutation   = f"Hi {contact_name.split()[0]}," \
                   if contact_name and contact_name != "Team" else "Hi,"

    opening = _llm_opening(inv_name, fault, site_name, config)

    body = f"""{salutation}

{opening}
Please review details below and confirm receipt of this dispatch.

----------------------------------------
SITE DETAILS
----------------------------------------
LLC:            {project_co}
Site:           {site_name}
Address:        {site_address or '—'}
Inverter:       {inv_name}{inv_detail}{_sibling_block(siblings, incident)}
System Size:    {system_kw} kW-DC

----------------------------------------
FAULT DETAILS
----------------------------------------
Fault Type:     {fault}
Details:        {details}
Detected:       {detected}
Duration:       {incident['duration_at_detection'] or '--'}
Priority:       {priority}
Ticket:         {all_refs}

----------------------------------------
ACTION REQUIRED
----------------------------------------
Please confirm:
  1. Receipt of this dispatch
  2. Estimated ETA for site visit
  3. Parts needed (please provide a written quote before ordering)

IMPORTANT: All cost items over $500 require written approval from {COMPANY_NAME}
before work proceeds. Please do not order parts or begin work without prior approval.

----------------------------------------
{_vendor_contact_block()}
----------------------------------------

{_vendor_signoff()}
"""
    return subject, body

def compose_escalation_email(incident, vendor, config, siblings=None):
    """No-reply escalation to vendor after 3 days of silence — one per visit."""
    prefix    = _subject_prefix(config)
    site_name = incident["ae_site_name"]
    inv_name  = incident["ae_inverter_name"]
    fault     = incident["fault_type"] or "Fault"
    tkt_ref   = f"TKT-{incident['incident_id']:05d}"
    dispatch_date = str(incident["dispatch_email_sent_at"] or "")[:10]
    days_since = ""
    if incident["dispatch_email_sent_at"]:
        d = (datetime.now() -
             _parse_dt(incident["dispatch_email_sent_at"])).days
        days_since = f"{d} days"

    siblings = list(siblings or [])
    if siblings:
        tkt_ref = ", ".join(_tkt(i) for i in [incident] + siblings)
        inv_name = f"{len(siblings) + 1} items"
        fault = "multiple issues" if len({(i["fault_type"] or "") for i in
                                          [incident] + siblings}) > 1 else fault
    subject = (f"{prefix}FOLLOW-UP: O&M Dispatch -- {site_name} -- "
               f"{inv_name} -- {fault} [No Reply {days_since}] [{tkt_ref}]")

    contact_name = vendor["contact_name"] if vendor else ""
    salutation   = (f"Hi {contact_name.split()[0]},"
                    if contact_name else "Hi,")

    body = f"""{salutation}

We have not received a response to our dispatch email sent on {dispatch_date}
regarding the fault at {site_name} ({inv_name}).

This inverter remains offline and is affecting production. Please respond urgently
with your availability and ETA for a site visit.

If you are unable to respond to this dispatch, please let us know immediately
so we can arrange alternative service.

----------------------------------------
Site:       {site_name}
Inverter:   {incident["ae_inverter_name"]}{_sibling_block(siblings, incident)}
Fault:      {fault}
Dispatched: {dispatch_date}
Ticket:     {tkt_ref}
----------------------------------------

Contact: {contact_address(FROM_EMAIL)}

{_vendor_signoff()}
"""
    return subject, body

def compose_batch_summary_email(monitoring_incidents, queued_incidents, config):
    """Batch summary to admin for BATCH (monitoring) and BATCH_QUEUE (timed-out) incidents."""
    prefix     = _subject_prefix(config)
    today      = datetime.now().strftime("%Y-%m-%d")
    total      = len(monitoring_incidents) + len(queued_incidents)
    subject    = internal_subject(
        f"{prefix}O&M DISPATCH Batch Review — {total} Incidents "
        f"({len(queued_incidents)} timed out) — {today}")

    def _row(inc):
        days = (datetime.now() -
                _parse_dt(inc["detected_at"])).days
        rev  = (f"${inc['revenue_at_risk_7day_usd']:,.0f}"
                if inc["revenue_at_risk_7day_usd"] else "--")
        return (f"  [{inc['incident_id']:3d}] {inc['ae_site_name']} | "
                f"{inc['ae_inverter_name']}\n"
                f"         Fault: {inc['fault_type'] or '--'} | "
                f"Open: {days} days | 28-day risk: {rev}")

    monitoring_block = ""
    if monitoring_incidents:
        rows = [_row(i) for i in monitoring_incidents]
        monitoring_block = (
            f"MONITORING ({len(monitoring_incidents)} incidents)\n"
            f"----------------------------------------\n"
            + "\n".join(rows)
        )

    queued_block = ""
    if queued_incidents:
        rows = [_row(i) for i in queued_incidents]
        queued_block = (
            f"TIMED OUT >14 days -- dispatch decision needed "
            f"({len(queued_incidents)} incidents)\n"
            f"----------------------------------------\n"
            + "\n".join(rows)
        )

    sections = "\n\n".join(s for s in [monitoring_block, queued_block] if s)

    body = f"""{ADMIN_NAME},

{total} BATCH incidents are open. Review and decide:
Dispatch vendor | Continue monitoring | Close as resolved.

----------------------------------------
{sections}

----------------------------------------
To dispatch one or more sites immediately:

  python3 scripts/3_dispatch.py --dispatch-incident <id>
  python3 scripts/3_dispatch.py --dispatch-incident <id1>,<id2>,<id3>

  Example: python3 scripts/3_dispatch.py --dispatch-incident 32,33

Sites not manually dispatched will auto-escalate to TIMED OUT section
above after {config.get('thresholds', {}).get('batch_timeout_days', 14)} days.

{COMPANY_NAME} O&M Manager
"""
    # ── HTML body (styled like AP Checker) ────────────────────────────────────
    now_str = datetime.now().strftime("%B %d, %Y %H:%M")
    timeout_days = config.get('thresholds', {}).get('batch_timeout_days', 14)

    def _html_table(incidents, section_title):
        if not incidents:
            return ""
        rows_html = ""
        for inc in incidents:
            days = (datetime.now() -
                    _parse_dt(inc["detected_at"])).days
            rev  = (f"${inc['revenue_at_risk_7day_usd']:,.0f}"
                    if inc["revenue_at_risk_7day_usd"] else "—")
            rows_html += f"""
            <tr>
              <td>{inc['incident_id']}</td>
              <td>{inc['ae_site_name'] or '—'}</td>
              <td>{inc['ae_inverter_name'] or '—'}</td>
              <td>{inc['fault_type'] or '—'}</td>
              <td style="text-align:right">{days}d</td>
              <td style="text-align:right">{rev}</td>
            </tr>"""
        return f"""
        <h3>{section_title} ({len(incidents)})</h3>
        <table border="1" cellpadding="6" cellspacing="0"
               style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:13px">
          <thead style="background:#f0f0f0">
            <tr>
              <th>ID</th><th>Site</th><th>Inverter</th>
              <th>Fault</th><th>Age</th><th>28-day Risk</th>
            </tr>
          </thead>
          <tbody>{rows_html}</tbody>
        </table>"""

    monitoring_html = _html_table(monitoring_incidents, "Monitoring")
    queued_html = _html_table(queued_incidents, "Timed Out — Dispatch Decision Needed")

    html_body = f"""
    <html><body style="font-family:Arial,sans-serif;font-size:14px;color:#222">
    <h2 style="color:#1a4e8a">O&M DISPATCH Batch Review</h2>
    <p>{now_str} &nbsp;|&nbsp; {total} BATCH incidents open</p>

    {monitoring_html}
    {queued_html}

    <h3>Actions</h3>
    <ul>
      <li>Dispatch vendor | Continue monitoring | Close as resolved</li>
      <li><code>python scripts/3_dispatch.py --dispatch-incident <id></code></li>
    </ul>

    <p style="color:#888;font-size:12px;margin-top:24px">
      Sites not manually dispatched will auto-escalate after {timeout_days} days.<br>
      Sent automatically by O&M Dispatch Engine.
    </p>
    </body></html>
    """

    return subject, body, html_body

# -- Gmail send/draft helpers --------------------------------------------------

def _build_mime(to, subject, body, thread_id=None):
    msg = MIMEMultipart("alternative")
    msg["To"]      = to
    msg["From"]    = FROM_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))
    return msg

def _encode_message(msg):
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    return raw

def send_email(provider, to, subject, body, thread_id=None):
    """Send immediately (used only for internal emails to admin). Returns (message_id, thread_id)."""
    # MailProvider.send_message applies internal_subject() (hard rule).
    message_id = provider.send_message(to, subject, body)
    # No thread_id round-trip on the provider-neutral MIME path; the caller
    # keeps its DB bookkeeping using the message id returned.
    return message_id, None

def draft_email(provider, to, subject, body, thread_id=None):
    """Save as a draft via the provider-neutral MailProvider. Returns (draft_id, message_id, thread_id)."""
    # create_draft NEVER applies internal_subject() — vendor drafts keep their
    # unprefixed subject, and the thread_id continuity is handled by the caller
    # via the provider-neutral get_thread where supported. GmailProvider's
    # create_draft returns draft_id + message id; thread id is the draft id for
    # a fresh draft, matching the legacy Gmail semantics.
    draft = provider.create_draft(to, subject, body)
    return draft.draft_id, draft.message_id, thread_id or draft.draft_id

def log_dispatch(conn, incident_id, action, mode, to_email, subject,
                 gmail_message_id=None, gmail_draft_id=None, notes=None):
    row = conn.execute("""
        INSERT INTO dispatch_log
            (incident_id, action, mode, to_email, subject,
             gmail_message_id, gmail_draft_id, notes)
        VALUES (?,?,?,?,?,?,?,?)
        RETURNING ticket_id
    """, (incident_id, action, mode, to_email, subject,
          gmail_message_id, gmail_draft_id, notes)).fetchone()
    return str(row["ticket_id"]) if row else None

def _abandon(conn, exc):
    """Roll the connection back after a handler caught an error.

    A DB error aborts the Postgres transaction; without a rollback every LATER
    group in the loop created its vendor draft and then failed its own UPDATE,
    leaving drafts the database never heard of. The message-level error is
    printed by the caller; a failing rollback is the caller's problem to see.
    """
    try:
        conn.rollback()
    except Exception as rb:
        print(f"         (!) rollback failed after {type(exc).__name__}: {rb}")


def _exit_code(dispatch_ok=True) -> int:
    """1 = a forced dispatch made nothing; 2 = ran but a draft or email failed."""
    if not dispatch_ok:
        return 1
    return HEALTH.exit_code()


# -- Visits: one open truck roll per (site, vendor) -----------------------------

OPEN_VISIT_STATUSES = ("DISPATCHED", "VENDOR_CONFIRMED", "PARTS_PENDING")


def _tkt(inc) -> str:
    return f"TKT-{inc['incident_id']:05d}"


def _open_visit_tickets(conn, inc, vendor_id, exclude=()):
    """Tickets already with this vendor at this site and not yet closed out."""
    kind, val = _site_key(inc)
    site_sql = "site_id = ?" if kind == "site" else "LOWER(TRIM(ae_site_name)) = ?"
    rows = conn.execute(f"""
        SELECT * FROM incident_tracker
        WHERE vendor_id = ?
          AND status IN ('DISPATCHED', 'VENDOR_CONFIRMED', 'PARTS_PENDING')
          AND {site_sql}
        ORDER BY dispatch_email_sent_at, incident_id
    """, (vendor_id, val)).fetchall()
    skip = set(exclude)
    return [r for r in rows if r["incident_id"] not in skip]


def as_visit_addon(subject, body, open_visit):
    """Turn a dispatch draft into an add-on for a visit the vendor already has."""
    refs = ", ".join(_tkt(m) for m in open_visit)
    subject = subject.replace("O&M Dispatch — ", "O&M Dispatch — ADD TO OPEN VISIT — ", 1)
    note = ("ADDITIONAL ITEM FOR YOUR OPEN VISIT: you already have an open "
            f"dispatch at this site ({refs}). Please cover the item(s) below on "
            "that same trip rather than scheduling a separate visit.\n")
    head, sep, rest = body.partition("\n\n")
    return subject, (f"{head}{sep}{note}\n{rest}" if sep else f"{note}\n{body}")


def _site_vendors(conn, inc):
    kind, val = _site_key(inc)
    if kind != "site":
        return []
    return conn.execute("""
        SELECT vc.company_name, vc.specialty
        FROM vendor_contacts vc
        JOIN vendor_site_assignments vsa ON vc.vendor_id = vsa.vendor_id
        WHERE vsa.site_id = ?
        ORDER BY vc.company_name
    """, (val,)).fetchall()


def _review_visit(conn, vendor, members, open_visit):
    try:
        import dispatch_review
        return dispatch_review.review_visit(vendor, members, open_visit,
                                            _site_vendors(conn, members[0]))
    except Exception as exc:
        print(f"         (review unavailable: {type(exc).__name__})")
        return None


def _report_review(review, members, vendor):
    import dispatch_review
    if review is None:
        print("         [DISPATCH REVIEW] unavailable — draft created unreviewed")
    elif review["ok"]:
        print("         [DISPATCH REVIEW] ok")
    else:
        print(f"         [DISPATCH REVIEW] FLAGGED — {dispatch_review.format_flags(review)}"
              f" | tickets {', '.join(_tkt(m) for m in members)}"
              f" | vendor {vendor['company_name']} — check this draft before sending")


def _log_review(conn, review, members, mode, to_email, subject):
    """Persist a flag so it reaches the admin status email and the O&M console."""
    if not review or review["ok"]:
        return
    import dispatch_review
    note = dispatch_review.format_flags(review)[:900]
    for m in members:
        log_dispatch(conn, m["incident_id"], "review_flag", mode, to_email,
                     subject, notes=note)
        conn.execute("""
            UPDATE incident_tracker
               SET notes = COALESCE(notes || ' | ', '') || ?
             WHERE incident_id = ?
        """, (f"DISPATCH REVIEW FLAG: {note}"[:600], m["incident_id"]))


# -- Dispatch action 1: HIGH_PRIORITY initial dispatch -------------------------

def dispatch_high_priority(gmail, conn, config, dry_run=False, only_ids=None):
    """Dispatch every pending ticket, or only ``only_ids`` when given.

    ``only_ids`` is how a person's "dispatch THIS ticket" stays that: the
    manual force-dispatch used to promote the named tickets and then run this
    over the whole queue, so approving one ticket also mailed the vendors of
    every other pending ticket at any site.
    """
    print("\n-- Action 1: HIGH_PRIORITY Initial Dispatch --------------------------")

    mode = config.get("mode", "test")
    incidents = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status = 'MONITORING'
          AND (priority = 'HIGH_PRIORITY'
               -- Scheduled PM and vendor-reported site work are actionable when
               -- raised, but they are not revenue-at-risk faults. Dispatching on
               -- origin keeps them out of the HIGH_PRIORITY metrics while still
               -- getting the vendor email sent.
               OR COALESCE(origin, 'alsoenergy') IN ('pm_scheduled', 'vendor_email'))
        ORDER BY detected_at
    """).fetchall()
    if only_ids is not None:
        wanted = {int(i) for i in only_ids}
        incidents = [inc for inc in incidents if inc["incident_id"] in wanted]

    # One visit per (site, vendor): resolve every vendor FIRST, then group, so a
    # different fault, a different detection day or a different location within
    # the site no longer splits one truck roll into several vendor emails.
    groups: dict = {}
    for _i in incidents:
        _v = find_vendor_for_incident(conn, _i)
        if not _v:
            print(f"  (!) NO VENDOR | {_i['ae_site_name'][:35]} | "
                  f"{_i['ae_inverter_name'][:30]} -- skipping")
            print(f"      site_id={_i['site_id']}  ae_site_name={_i['ae_site_name']!r}")
            print("      Fix: run python scripts/setup-om-db.py --refresh-vendors")
            continue
        _g = groups.setdefault(_visit_key(_i, _v["vendor_id"]),
                               {"vendor": _v, "members": []})
        _g["members"].append(_i)

    grouped = sum(1 for g in groups.values() if len(g["members"]) > 1)
    print(f"  Pending HIGH_PRIORITY dispatches: {len(incidents)} "
          f"in {len(groups)} visit(s)")
    if grouped:
        for g in groups.values():
            if len(g["members"]) > 1:
                print(f"    grouped: {g['members'][0]['ae_site_name'][:28]} | "
                      f"{g['vendor']['company_name'][:24]} "
                      f"-> {len(g['members'])} items, 1 vendor email")

    drafts_created = 0
    for _grp in groups.values():
        vendor, _group = _grp["vendor"], _grp["members"]
        inc, siblings = _group[0], _group[1:]
        site, inv = get_site_details(conn, inc)

        # Physical-site capacity (sum of inverters at this location only)
        site_kw_row = conn.execute(
            "SELECT SUM(rated_kw) AS site_kw FROM inverter_registry WHERE ae_site_name = ?",
            (inc["ae_site_name"],)
        ).fetchone()
        site_kw_dc = site_kw_row["site_kw"] if site_kw_row and site_kw_row["site_kw"] else None

        to_email = vendor["dispatch_email"]
        subject, body = compose_dispatch_email(inc, vendor, site, inv, config,
                                               site_kw_dc=site_kw_dc, siblings=siblings)

        # Attach to a visit already open with this vendor at this site instead
        # of starting a second truck roll. Still a DRAFT a human reviews — it
        # cannot be a reply on the open thread (create_draft has no thread
        # parameter on either mail backend), so it names the open tickets.
        open_visit = _open_visit_tickets(conn, inc, vendor["vendor_id"],
                                         exclude=[m["incident_id"] for m in _group])
        action = "dispatch_draft"
        if open_visit:
            subject, body = as_visit_addon(subject, body, open_visit)
            action = "visit_addon_draft"

        print(f"  {'SEND' if _om_vendor_how() == 'send' else 'DRAFT'} -> "
              f"{vendor['company_name'][:25]} "
              f"<{to_email}> | {inc['ae_site_name'][:30]} | "
              f"{inc['ae_inverter_name'][:25]}"
              + (f" | ADD-ON to open visit "
                 f"({', '.join(_tkt(m) for m in open_visit)})" if open_visit else ""))

        # Review only: the model judges vendor fit and grouping and may FLAG.
        # It never changes what is drafted.
        review = _review_visit(conn, vendor, _group, open_visit)
        _report_review(review, _group, vendor)
        how = _om_vendor_how(review)
        if how == "draft" and outbound_settings().sends("om_vendor"):
            print("         HELD AS DRAFT — the dispatch review flagged this visit")

        if dry_run:
            print(f"         Subject: {subject}")
            if siblings:
                print(f"         covers {len(_group)} incidents: "
                      + ", ".join(str(m["incident_id"]) for m in _group))
            drafts_created += 1
            continue

        try:
            # Intent is committed BEFORE the draft exists, and a draft recorded
            # but not yet acted on (crash before the UPDATE below) is reused
            # rather than drafted twice. See core/db_items.create_draft_once.
            made = deliver_once(
                conn, gmail, inc["incident_id"], action, to=to_email,
                subject=subject, body=body, mode=mode, how=how,
                reuse_created_within_hours=24)
            draft_id, msg_id = made.draft_id, made.message_id
            # A sent message has a real conversation id. A fresh draft's thread
            # id is its own id until a human sends it (gmail_thread_ids).
            thread_id = (made.thread_id or msg_id) if made.sent else draft_id

            # Every incident in the group rides the same vendor thread, so a
            # reply on that thread advances all of them together.
            for member in _group:
                conn.execute("""
                    UPDATE incident_tracker
                        SET status                 = 'DISPATCHED',
                            vendor_id              = ?,
                            dispatch_email_sent_at = CURRENT_TIMESTAMP,
                            gmail_thread_id        = ?,
                            gmail_message_id       = ?,
                            updated_at             = CURRENT_TIMESTAMP
                        WHERE incident_id = ?
                """, (vendor["vendor_id"], thread_id, msg_id, member["incident_id"]))

            # Log each ticket so per-incident history is preserved
            # The anchor ticket's row was written by create_draft_once.
            ticket_id = made.ticket_id
            for member in _group[1:]:
                log_dispatch(conn, member["incident_id"], action, mode,
                             to_email, subject, msg_id, draft_id)
            _log_review(conn, review, _group, mode, to_email, subject)

            conn.commit()
            drafts_created += 1
            short = ticket_id[:8] if ticket_id else "?"
            print(f"         [OK] {action} {'SENT' if made.sent else 'drafted'} "
                  f"| ticket={short} | msg_id={(msg_id or '')[:12]}...")

        except Exception as e:
            _abandon(conn, e)
            HEALTH.fail(f"dispatch draft for {', '.join(_tkt(m) for m in _group)}: {e}")
            if isinstance(e, DraftPendingError):
                HEALTH.side_effect_failed(str(e))
            print(f"         [X] Draft failed: {e}")

    return drafts_created

# -- Dispatch action 2: BATCH_QUEUE summary to admin ---------------------------

def dispatch_batch_summary(gmail, conn, config, dry_run=False):
    print("\n-- Action 2: BATCH_QUEUE Summary to Admin ---------------------------")

    mode = config.get("mode", "test")

    # Once-per-day gate: skip if we already sent a batch summary today in this mode
    today_str = datetime.now().strftime("%Y-%m-%d")
    already_sent = conn.execute("""
        SELECT COUNT(*) AS n FROM dispatch_log
        WHERE action = 'batch_summary_send'
          AND mode  = ?
          AND sent_at >= ?
    """, (mode, today_str)).fetchone()["n"]
    if already_sent and not dry_run:
        print(f"  Already sent today ({today_str}) — skipping.")
        return

    monitoring_incidents = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status   = 'MONITORING'
          AND priority = 'BATCH'
        ORDER BY detected_at
    """).fetchall()

    queued_incidents = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status = 'BATCH_QUEUE'
        ORDER BY detected_at
    """).fetchall()

    total = len(monitoring_incidents) + len(queued_incidents)
    print(f"  BATCH monitoring: {len(monitoring_incidents)}  "
          f"BATCH_QUEUE (timed out): {len(queued_incidents)}")
    if not total:
        return

    # --- Send batch summary email to admin ---
    to_email = config["email"].get("weekly_report_recipient") or getattr(CONFIG, "notification_email", None) or CONFIG.admin_email
    subject, body, html_body = compose_batch_summary_email(
        monitoring_incidents, queued_incidents, config)

    print(f"  SEND -> {to_email}")
    if dry_run:
        print(f"  Subject: {subject}")
        return

    try:
        log_content = _read_log(_LOG_FILE) if _LOG_FILE else None
        msg_id, thread_id = _send_admin_html_email(
            gmail, to_email, subject, body,
            html_body=html_body, log_content=log_content)
        log_dispatch(conn, None, "batch_summary_send", mode,
                     to_email, subject, msg_id, None,
                     notes=f"Batch of {total} incidents "
                           f"({len(queued_incidents)} timed out)")
        conn.commit()
        print(f"  [OK] SENT | msg_id={msg_id[:12]}...")
    except Exception as e:
        _abandon(conn, e)
        HEALTH.side_effect_failed(f"batch summary email: {e}")
        print(f"  [X] Error: {e}")

# -- Dispatch action 2b: HP dispatch status summary ----------------------------

def compose_dispatch_status_email(dispatched, parts_pending, vendor_confirmed,
                                   pending_closeout, config, review_flags=None,
                                   unsent=None, unassigned=None):
    """Daily HP status email to admin covering all in-flight HIGH_PRIORITY incidents.

    `review_flags` are today's dispatch-review flags (dispatch_log
    action='review_flag'); they lead the email and the subject, because each
    one is a draft a human should check before sending it to the vendor.

    ``unsent`` are dispatch drafts nobody has sent (``_unsent_visits``) and
    ``unassigned`` are vendor-reported issues no site could be found for. Both
    LEAD the email: each is work the platform believes is in hand that nobody
    has actually started, which is what the Pine Hollow drafts were.
    """
    prefix  = _subject_prefix(config)
    today   = datetime.now().strftime("%Y-%m-%d")
    total   = len(dispatched) + len(parts_pending) + len(vendor_confirmed) + len(pending_closeout)
    review_flags = list(review_flags or [])
    unsent = list(unsent or [])
    unassigned = list(unassigned or [])
    flag_tag = (f" — {len(review_flags)} REVIEW FLAG(S)" if review_flags else "")
    if unsent:
        flag_tag = f" — {len(unsent)} UNSENT DRAFT(S)" + flag_tag
    if unassigned:
        flag_tag = f" — {len(unassigned)} UNASSIGNED" + flag_tag
    subject = internal_subject(f"{prefix}O&M DISPATCH Status — {total} Active{flag_tag} — {today}")

    def _days_since(dt_str):
        if not dt_str:
            return "--"
        try:
            return str((datetime.now() - _parse_dt(dt_str)).days)
        except Exception:
            return "--"

    unsent_ids = {t["incident_id"] for u in unsent for t in u["tickets"]}

    def _dispatched_row(inc, vendor_name):
        days_open     = _days_since(inc["detected_at"])
        days_dispatch = _days_since(inc["dispatch_email_sent_at"])
        last_reply    = inc["last_vendor_reply_at"] or "No reply yet"
        if inc["incident_id"] in unsent_ids:
            last_reply = "DRAFT NOT SENT - the vendor has not been contacted"
        esc           = " *** NO-REPLY ESCALATION PENDING ***" if inc["escalation_draft_created"] == -1 else ""
        return (f"  [{inc['incident_id']:3d}] {inc['ae_site_name']}\n"
                f"         Inverter : {inc['ae_inverter_name']}\n"
                f"         Fault    : {inc['fault_type'] or '--'} | Open: {days_open}d\n"
                f"         Vendor   : {vendor_name or '--'} | Dispatched: {days_dispatch}d ago\n"
                f"         Reply    : {last_reply}{esc}")

    def _parts_row(inc, vendor_name):
        quote = f"${inc['quote_amount_usd']:,.0f}" if inc["quote_amount_usd"] else "amount TBD"
        days_open = _days_since(inc["detected_at"])
        return (f"  [{inc['incident_id']:3d}] {inc['ae_site_name']}\n"
                f"         Inverter : {inc['ae_inverter_name']}\n"
                f"         Vendor   : {vendor_name or '--'} | Quote: {quote} | Open: {days_open}d\n"
                f"         Action   : Approval draft in Gmail — review and send")

    def _confirmed_row(inc, vendor_name):
        days_since = _days_since(inc["vendor_confirmed_at"])
        return (f"  [{inc['incident_id']:3d}] {inc['ae_site_name']}\n"
                f"         Inverter : {inc['ae_inverter_name']}\n"
                f"         Vendor   : {vendor_name or '--'} | Confirmed: {days_since}d ago\n"
                f"         Action   : Close incident in O&M Console when vendor confirms complete")

    def _closeout_row(inc, vendor_name):
        days_since = _days_since(inc["ae_normal_at"])
        return (f"  [{inc['incident_id']:3d}] {inc['ae_site_name']}\n"
                f"         Inverter : {inc['ae_inverter_name']}\n"
                f"         Vendor   : {vendor_name or '--'} | AE Normal: {days_since}d ago\n"
                f"         Action   : Close incident in O&M Console to mark CLOSED")

    def _build_section(title, rows_fn, incidents):
        if not incidents:
            return ""
        rows = [rows_fn(i, i["vendor"]) for i in incidents]
        return (f"{title} ({len(incidents)})\n"
                f"----------------------------------------\n"
                + "\n\n".join(rows))

    sections = "\n\n".join(s for s in [
        _build_section("DISPATCHED — awaiting vendor reply",    _dispatched_row, dispatched),
        _build_section("PARTS PENDING — approval needed",       _parts_row,      parts_pending),
        _build_section("VENDOR CONFIRMED — ready to close out", _confirmed_row,  vendor_confirmed),
        _build_section("PENDING CLOSEOUT — AE shows Normal",    _closeout_row,   pending_closeout),
    ] if s)

    body = f"""{ADMIN_NAME},

{total} HIGH_PRIORITY incident(s) are active.

----------------------------------------
{sections}

----------------------------------------
{COMPANY_NAME} O&M Manager
"""
    if review_flags:
        lines = "\n".join(
            f"  TKT-{r['incident_id']:05d} | {(r['to_email'] or '')[:32]} | {r['notes']}"
            for r in review_flags)
        body = ("!! DISPATCH REVIEW FLAGS — check these drafts before sending\n"
                f"{lines}\n\n") + body
    if unsent:
        lines = "\n".join(
            f"  UNSENT DRAFT {u['days']}d | {u['vendor'] or 'no vendor'} | "
            f"{u['site']} | {', '.join(_tkt(t) for t in u['tickets'])}"
            for u in unsent)
        body = ("!! UNSENT DRAFT — these dispatch emails are still Gmail drafts. The "
                "vendor has not been contacted and no follow-up will be drafted "
                "until you send them.\n"
                f"{lines}\n\n") + body
    if unassigned:
        lines = "\n".join(
            f"  {_tkt(t)} | {(t['ae_site_name'] or '?')[:40]} | "
            f"{(t['work_category'] or t['fault_type'] or '')[:24]} | "
            f"{(t['fault_details'] or '')[:80]}"
            for t in unassigned)
        body = ("!! UNASSIGNED — vendor-reported issues no site could be matched to; "
                "pick the site in the O&M console so dispatch can route them.\n"
                f"{lines}\n\n") + body
    return subject, body


def _unassigned_tickets(conn):
    """Open vendor-reported tickets whose site could not be resolved (Q7)."""
    return conn.execute("""
        SELECT * FROM incident_tracker
        WHERE site_id IS NULL
          AND COALESCE(origin, 'alsoenergy') = 'vendor_email'
          AND status NOT IN ('CLOSED', 'RESOLVED')
        ORDER BY incident_id
    """).fetchall()


def _unsent_visits(gmail, conn, dispatched):
    """DISPATCHED tickets whose dispatch draft nobody has sent, one entry per
    thread (a visit's tickets share one draft). Needs live Gmail; with no
    provider (dry run) nothing can be known and nothing is reported."""
    if gmail is None:
        return []
    by_thread: dict = {}
    for inc in dispatched:
        if inc["gmail_thread_id"]:
            by_thread.setdefault(inc["gmail_thread_id"], []).append(inc)
    out = []
    for tickets in by_thread.values():
        _tid, _thread, state = _live_thread_state(gmail, conn, tickets[0])
        if state != "unsent":
            continue
        first = tickets[0]
        try:
            days = (datetime.now() - _parse_dt(first["dispatch_email_sent_at"])).days
        except Exception:
            days = 0
        out.append({"tickets": tickets, "days": days, "site": first["ae_site_name"],
                    "vendor": first["vendor"] if "vendor" in first.keys() else None})
    out.sort(key=lambda u: -u["days"])
    return out

def dispatch_hp_status_summary(gmail, conn, config, dry_run=False):
    print("\n-- Action 2b: HP Dispatch Status to Admin ------------------------")

    mode      = config.get("mode", "test")
    today_str = datetime.now().strftime("%Y-%m-%d")

    already_sent = conn.execute("""
        SELECT COUNT(*) AS n FROM dispatch_log
        WHERE action  = 'dispatch_status_send'
          AND mode    = ?
          AND sent_at >= ?
    """, (mode, today_str)).fetchone()["n"]
    if already_sent and not dry_run:
        print(f"  Already sent today ({today_str}) — skipping.")
        return

    def _fetch(status):
        return conn.execute("""
            SELECT it.*, vc.company_name AS vendor
            FROM incident_tracker it
            LEFT JOIN vendor_contacts vc ON vc.vendor_id = it.vendor_id
            WHERE it.status = ?
            ORDER BY it.dispatch_email_sent_at
        """, (status,)).fetchall()

    dispatched       = _fetch("DISPATCHED")
    parts_pending    = _fetch("PARTS_PENDING")
    vendor_confirmed = _fetch("VENDOR_CONFIRMED")
    pending_closeout = _fetch("PENDING_CLOSEOUT")

    total = len(dispatched) + len(parts_pending) + len(vendor_confirmed) + len(pending_closeout)
    unsent = _unsent_visits(gmail, conn, dispatched)
    unassigned = _unassigned_tickets(conn)
    if unsent:
        print(f"  UNSENT DRAFTS: {len(unsent)} visit(s) still waiting to be sent")
    if unassigned:
        print(f"  UNASSIGNED vendor reports: {len(unassigned)}")
    review_flags = conn.execute("""
        SELECT incident_id, to_email, notes FROM dispatch_log
        WHERE action = 'review_flag' AND mode = ? AND sent_at >= ?
        ORDER BY log_id
    """, (mode, today_str)).fetchall()
    if review_flags:
        print(f"  Review flags today: {len(review_flags)}")
    print(f"  DISPATCHED: {len(dispatched)}  PARTS_PENDING: {len(parts_pending)}  "
          f"VENDOR_CONFIRMED: {len(vendor_confirmed)}  PENDING_CLOSEOUT: {len(pending_closeout)}")

    if not total and not unassigned:
        print("  No active HP incidents — skipping.")
        return

    to_email = config["email"].get("weekly_report_recipient") or getattr(CONFIG, "notification_email", None) or CONFIG.admin_email
    subject, body = compose_dispatch_status_email(
        dispatched, parts_pending, vendor_confirmed, pending_closeout, config,
        review_flags=review_flags, unsent=unsent, unassigned=unassigned)

    print(f"  SEND -> {to_email}")
    if dry_run:
        print(f"  Subject: {subject}")
        return

    try:
        log_content = _read_log(_LOG_FILE) if _LOG_FILE else None
        msg_id, thread_id = _send_admin_html_email(
            gmail, to_email, subject, body, log_content=log_content)
        log_dispatch(conn, None, "dispatch_status_send", mode,
                     to_email, subject, msg_id, None,
                     notes=f"HP status: {total} active incidents")
        conn.commit()
        print(f"  [OK] SENT | msg_id={msg_id[:12]}...")
    except Exception as e:
        _abandon(conn, e)
        HEALTH.side_effect_failed(f"dispatch status email: {e}")
        print(f"  [X] Error: {e}")

# -- Dispatch action 3: Vendor no-reply escalation drafts ----------------------

# Stale-draft-thread recovery lives in core/gmail_thread_ids.py — ONE
# definition, shared with 4-monitor-threads.py. Both files carried verbatim
# copies until 2026-08-17 and the two _recover_thread_id copies had already
# drifted; the draft-id pattern also had to be widened to signed ids (r-<digits>)
# in both places at once. Same rule as core/inverter_names.py and core/gcp_jobs.py.
from core.gmail_thread_ids import (  # noqa: E402
    is_stale_thread_error as _is_stale_thread_error,
    record_recovered_thread,
    recover_thread_id as _core_recover_thread_id,
)


def _recover_thread_id(gmail, conn, incident):
    return _core_recover_thread_id(gmail, conn, incident, indent="  ")


def _live_thread_state(gmail, conn, inc):
    """Resolve a Gmail thread that is safe to thread a new draft onto.

    The first dispatch stores the *draft's* id in gmail_thread_id (a fresh draft
    has thread_id == message_id). A draft id is NOT a real conversation thread:
    feeding it back into drafts().create as a threadId yields a malformed draft
    (empty To/body), and once the human sends the draft the id 404s.

    Returns ``(thread_id, thread_obj, state)`` where state is one of

    - ``"live"``    a real conversation exists (thread_id / thread_obj set)
    - ``"unsent"``  the dispatch draft has NOT been sent — the vendor has been
                    told nothing, so "no reply" means nothing yet
    - ``"none"``    the ticket carries no thread id at all
    - ``"unknown"`` the lookup failed; we could not tell

    The no-reply clock starts when the human SENDS the draft, not when the
    platform created it: a draft nobody sent used to earn the vendor a "we have
    not received a response" follow-up (the Pine Hollow drafts).
    """
    thread_id = inc["gmail_thread_id"]
    if not thread_id:
        return None, None, "none"

    try:
        thread = gmail.get_thread(thread_id)
        msgs = thread.get("messages", [])
        # Only thread onto a real conversation — ignore draft-only threads.
        if any("DRAFT" not in (m.get("labelIds") or []) for m in msgs):
            return thread_id, thread, "live"
        return None, None, "unsent"
    except Exception as e:
        if _is_stale_thread_error(str(e), thread_id):
            recovered = _recover_thread_id(gmail, conn, inc)
            if recovered:
                print(f"  -> Recovered thread_id={recovered[:16]}... (updating DB)")
                record_recovered_thread(conn, inc, thread_id, recovered)
                conn.commit()
                try:
                    thread = gmail.get_thread(recovered)
                    return recovered, thread, "live"
                except Exception as e2:
                    print(f"  (!) Re-fetch after recovery failed ({e2})")
                    return None, None, "unknown"
            # Keep the draft id: the draft is simply not sent yet. Clearing it
            # to NULL is what made recovery impossible once it WAS sent.
            print("  (!) No sent thread yet — dispatch draft not sent; keeping its id")
            return None, None, "unsent"
        print(f"  (!) Thread lookup failed ({e})")
        return None, None, "unknown"


def _live_thread(gmail, conn, inc):
    """``(thread_id, thread_obj)`` for callers that only need a thread to reply
    onto; ``(None, None)`` for every non-live state. See _live_thread_state."""
    thread_id, thread, state = _live_thread_state(gmail, conn, inc)
    return (thread_id, thread) if state == "live" else (None, None)


def _first_sent_at(thread):
    """When the first non-draft message in ``thread`` was sent, or None."""
    stamps = []
    for m in (thread or {}).get("messages", []):
        if "DRAFT" in (m.get("labelIds") or []):
            continue
        try:
            ms = int(m.get("internalDate") or 0)
        except (TypeError, ValueError):
            ms = 0
        if ms:
            stamps.append(datetime.fromtimestamp(ms / 1000))
            continue
        d = _parse_dt(m.get("date")) if m.get("date") else None
        if d:
            stamps.append(d)
    return min(stamps) if stamps else None


def _vendor_replied(thread, vendor):
    """True when a message in ``thread`` came from the vendor — including one
    relayed through our own Google Group (``'Acme Pest' via Operations``),
    which carries OUR domain and used to read as "not a reply"."""
    our_domain = FROM_EMAIL.split("@")[-1].lower()
    ident = (vendor_identity(vendor["vendor_id"], vendor["company_name"],
                             vendor["dispatch_email"], vendor["specialty"])
             if vendor else None)
    for m in (thread or {}).get("messages", []):
        frm = get_header(m, "from")
        if not frm:
            continue
        if our_domain not in frm.lower():
            return True
        if ident is not None and vendor_for_sender(frm, [ident]) is not None:
            return True
    return False

def dispatch_escalations(gmail, conn, config, dry_run=False):
    print("\n-- Action 3: Escalation Drafts (No Vendor Reply) ---------------------")

    mode      = config.get("mode", "test")
    incidents = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status                   = 'DISPATCHED'
          AND escalation_draft_created = -1
    """).fetchall()

    print(f"  Pending escalations: {len(incidents)}")

    # One escalation per visit. Tickets drafted together share one vendor email,
    # so they must share one follow-up too — #234/#236 got two escalation
    # drafts on 2026-08-03 for a single dispatch email.
    visits: dict = {}
    for inc in incidents:
        visits.setdefault(_visit_key(inc, inc["vendor_id"]), []).append(inc)

    for members in visits.values():
        first = members[0]
        vendor = conn.execute(
            "SELECT * FROM vendor_contacts WHERE vendor_id=?",
            (first["vendor_id"],)
        ).fetchone() if first["vendor_id"] else None

        if not vendor or not vendor["dispatch_email"]:
            print(f"  (!) NO VENDOR EMAIL | {first['ae_site_name'][:35]} -- skipping")
            continue

        # Live Gmail thread check per ticket — resolve a real conversation
        # (recovering it if the human already sent the dispatch draft, ignoring
        # draft-only threads) so we never escalate over an existing vendor reply.
        pending, thread_id = [], None
        no_reply_days = OM_CONFIG.get("thresholds", {}).get(
            "vendor_no_reply_escalation_days", 3)
        for inc in members:
            t_id, thread, state = _live_thread_state(gmail, conn, inc)
            if state != "live":
                # The vendor was never told (draft unsent) or we could not look.
                # Either way "no response" is not established: no follow-up.
                why = {"unsent": "dispatch draft not sent yet",
                       "none": "no thread recorded",
                       "unknown": "thread lookup failed"}[state]
                print(f"  SKIPPED ({why}) | {inc['ae_site_name'][:35]} | {_tkt(inc)}")
                if state == "unknown":
                    HEALTH.degraded(f"{_tkt(inc)}: escalation skipped, {why}")
                continue
            has_reply = _vendor_replied(thread, vendor)
            sent_at = _first_sent_at(thread)
            if (not has_reply and sent_at is not None
                    and (datetime.now() - sent_at).days < no_reply_days):
                print(f"  SKIPPED (dispatch sent {(datetime.now() - sent_at).days}d ago, "
                      f"under {no_reply_days}d) | {inc['ae_site_name'][:35]} | {_tkt(inc)}")
                continue
            if has_reply:
                conn.execute("""
                    UPDATE incident_tracker
                       SET escalation_draft_created = 0,
                           last_vendor_reply_at     = CURRENT_TIMESTAMP,
                           notes = COALESCE(notes || ' | ', '') ||
                                   'Escalation suppressed: reply found in live thread check',
                           updated_at               = CURRENT_TIMESTAMP
                     WHERE incident_id = ?
                """, (inc["incident_id"],))
                conn.commit()
                print(f"  SKIPPED (reply in thread) | {inc['ae_site_name'][:35]} | {_tkt(inc)}")
                continue
            pending.append(inc)
            thread_id = thread_id or t_id

        if not pending:
            continue

        to_email = vendor["dispatch_email"]
        subject, body = compose_escalation_email(pending[0], vendor, config,
                                                 siblings=pending[1:])
        how = _om_vendor_how()
        print(f"  {how.upper()} -> {vendor['company_name'][:25]} | "
              f"{pending[0]['ae_site_name'][:30]} | "
              f"{len(pending)} ticket(s): {', '.join(_tkt(i) for i in pending)}")

        if dry_run:
            print(f"         Subject: {subject}")
            continue

        try:
            made = deliver_once(
                conn, gmail, pending[0]["incident_id"], "escalation_draft",
                to=to_email, subject=subject, body=body, mode=mode, how=how,
                reuse_created_within_hours=24)
            msg_id, draft_id = made.message_id, made.draft_id
            for inc in pending:
                conn.execute("""
                    UPDATE incident_tracker
                        SET escalation_draft_created = 1,
                            updated_at               = CURRENT_TIMESTAMP
                        WHERE incident_id = ?
                """, (inc["incident_id"],))
            for inc in pending[1:]:
                log_dispatch(conn, inc["incident_id"], "escalation_draft", mode,
                             to_email, subject, msg_id, draft_id)
            conn.commit()
            print(f"         [OK] Escalation {'SENT' if made.sent else 'drafted'} "
                  f"| msg_id={(msg_id or '')[:12]}...")

        except Exception as e:
            _abandon(conn, e)
            HEALTH.fail(f"escalation draft for {', '.join(_tkt(i) for i in pending)}: {e}")
            if isinstance(e, DraftPendingError):
                HEALTH.side_effect_failed(str(e))
            print(f"         [X] Error: {e}")

# -- Dispatch action 5: Redispatch an already-DISPATCHED incident --------------

def redispatch_incident(gmail, conn, config, incident_id: int, dry_run: bool = False):
    """
    Create a fresh Gmail draft for an incident regardless of its current status.
    Used when a draft was lost, vendor changed, or admin wants a new email.
    Does NOT change the incident status — just adds a new draft to the thread.
    """
    print(f"\n-- Action 5: Redispatch Incident {incident_id} -----------------------")

    inc = conn.execute(
        "SELECT * FROM incident_tracker WHERE incident_id=?", (incident_id,)
    ).fetchone()
    if not inc:
        print(f"  [!] incident_id={incident_id} not found")
        return

    vendor = find_vendor_for_incident(conn, inc)
    if not vendor:
        print(f"  [!] No vendor assigned for {inc['ae_site_name']} — cannot redispatch")
        return

    site, inv = get_site_details(conn, inc)

    site_kw_row = conn.execute(
        "SELECT SUM(rated_kw) AS site_kw FROM inverter_registry WHERE ae_site_name = ?",
        (inc["ae_site_name"],)
    ).fetchone()
    site_kw_dc = site_kw_row["site_kw"] if site_kw_row and site_kw_row["site_kw"] else None

    to_email = vendor["dispatch_email"]
    subject, body = compose_dispatch_email(inc, vendor, site, inv, config, site_kw_dc=site_kw_dc)

    print(f"  Status: {inc['status']} | Site: {inc['ae_site_name'][:35]}")
    print(f"  DRAFT -> {vendor['company_name'][:30]} <{to_email}>")

    if dry_run:
        print(f"  [DRY] Subject: {subject}")
        return

    try:
        # Reply into the real conversation if one exists, otherwise start fresh.
        # Never thread onto a draft id — that yields a malformed (empty To/body)
        # draft. _live_thread returns None for draft-only / missing threads.
        mode = config.get("mode", "test")
        made = deliver_once(conn, gmail, incident_id, "redispatch_draft",
                            to=to_email, subject=subject, body=body, mode=mode,
                            how=_om_vendor_how())
        ticket_id, msg_id = made.ticket_id, made.message_id
        if made.sent and made.thread_id:
            # A redispatch that LEFT is the ticket's live vendor thread now.
            conn.execute("UPDATE incident_tracker SET gmail_thread_id = ?, "
                         "gmail_message_id = ?, updated_at = CURRENT_TIMESTAMP "
                         "WHERE incident_id = ?", (made.thread_id, msg_id, incident_id))
        conn.commit()
        short = ticket_id[:8] if ticket_id else "?"
        print(f"  [OK] Redispatch {'SENT' if made.sent else 'draft created'} "
              f"| ticket={short} | msg_id={(msg_id or '')[:12]}...")
    except Exception as e:
        _abandon(conn, e)
        HEALTH.fail(f"redispatch draft for {_tkt(inc)}: {e}")
        print(f"  [X] Error: {e}")

# -- Dispatch summary ----------------------------------------------------------

def print_dispatch_summary(conn, config, dry_run=False):
    mode = config.get("mode", "test")
    print(f"\n-- Dispatch Summary  [mode={mode}] -----------------------------------")

    rows = conn.execute("""
        SELECT action, COUNT(*) n
        FROM dispatch_log
        WHERE DATE(sent_at) = CURRENT_DATE
          AND (incident_id IS NOT NULL OR action LIKE '%batch%')
        GROUP BY action
        ORDER BY action
    """).fetchall()

    if rows:
        for r in rows:
            print(f"  {r['action']:30s}: {r['n']}")
    else:
        print("  No dispatches today.")

    # Only check in real runs -- in dry-run vendor_id is never written
    if not dry_run:
        no_vendor = conn.execute("""
            SELECT ae_site_name, ae_inverter_name
            FROM incident_tracker
            WHERE status   = 'MONITORING'
              AND priority = 'HIGH_PRIORITY'
              AND vendor_id IS NULL
        """).fetchall()
        if no_vendor:
            print(f"\n  (!) {len(no_vendor)} HIGH_PRIORITY incident(s) have no vendor:")
            for r in no_vendor:
                print(f"    {r['ae_site_name'][:35]} | {r['ae_inverter_name'][:30]}")
            print("    -> Add vendor emails to vendor-contacts.json, re-run setup_om_db.py")

# -- Dispatch action 4: Manual force-dispatch of specific BATCH incidents ------

def force_dispatch_incidents(gmail, conn, config,
                             incident_ids, dry_run=False):
    """
    Promote specific BATCH or BATCH_QUEUE incidents to HIGH_PRIORITY/MONITORING
    and immediately dispatch them.  Used via --dispatch-incident <id>[,<id>...].
    Returns number of drafts actually created (0 = nothing happened).
    """
    print("\n-- Action 4: Manual Force-Dispatch -----------------------------------")

    valid = []
    no_vendor_ids = []
    for iid in incident_ids:
        inc = conn.execute(
            "SELECT * FROM incident_tracker WHERE incident_id=?", (iid,)
        ).fetchone()
        if not inc:
            print(f"  [!] incident_id={iid} not found -- skipping")
            continue
        if inc["status"] not in ("MONITORING", "BATCH_QUEUE"):
            print(f"  [!] id={iid} status={inc['status']} -- "
                  f"only MONITORING/BATCH_QUEUE incidents can be force-dispatched")
            continue

        vendor = find_vendor_for_incident(conn, inc)
        if not vendor:
            print(f"  [!] NO VENDOR | id={iid} | {inc['ae_site_name'][:35]} | "
                  f"{inc['ae_inverter_name'][:25]}")
            print(f"      site_id={inc['site_id']}  ae_site_name={inc['ae_site_name']!r}")
            print("      Fix: run python scripts/setup-om-db.py --refresh-vendors")
            no_vendor_ids.append(iid)
            continue  # Do NOT promote — no point raising priority if we can't dispatch

        vendor_str = f"{vendor['company_name']} <{vendor['dispatch_email']}>"
        print(f"  PROMOTE id={iid} | {inc['ae_site_name'][:35]} | "
              f"{inc['ae_inverter_name'][:25]}")
        print(f"         -> {vendor_str}")
        valid.append(iid)

        if not dry_run:
            conn.execute("""
                UPDATE incident_tracker
                    SET priority   = 'HIGH_PRIORITY',
                        status     = 'MONITORING',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE incident_id = ?
            """, (iid,))

    if no_vendor_ids:
        print(f"\n  [ERROR] {len(no_vendor_ids)} incident(s) skipped — no vendor assigned.")
        print("  Run: python scripts/setup-om-db.py --refresh-vendors  then retry.")

    if not valid:
        print("  Nothing to dispatch.")
        return 0

    if dry_run:
        print(f"\n  [DRY] Live run would promote + dispatch {len(valid)} incident(s) above.")
        return len(valid)

    conn.commit()
    # Dispatch the tickets that were NAMED, and nothing else in the queue.
    return dispatch_high_priority(gmail, conn, config, dry_run=False,
                                  only_ids=valid)

# -- Main ----------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="O&M -- Gmail dispatch engine"
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be sent without making Gmail calls")
    parser.add_argument("--type", choices=["hp", "batch", "escalation", "all"],
                        default="all",
                        help="Which dispatch type to run (default: all)")
    parser.add_argument("--dispatch-incident", metavar="ID[,ID...]",
                        help="Force-dispatch specific BATCH/BATCH_QUEUE incident(s) "
                             "by incident_id. Comma-separated for multiple.")
    parser.add_argument("--redispatch-incident", metavar="ID",
                        help="Re-draft dispatch email for a single incident regardless "
                             "of status (e.g. already DISPATCHED). Single ID only.")
    args = parser.parse_args()

    config = OM_CONFIG
    mode   = config.get("mode", "test")

    global _LOG_FILE
    _LOG_FILE = _setup_dispatch_log(config)

    print("=" * 72)
    print(f"  O&M -- Dispatch Engine  [mode={mode}]"
          f"  {'[DRY RUN]' if args.dry_run else ''}")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print("=" * 72)

    if mode == "production":
        print("  PRODUCTION MODE -- all vendor emails saved as Gmail drafts for review")
    else:
        print("  TEST MODE -- all emails saved as Gmail drafts with [TEST] prefix")

    conn = open_db()

    if args.dry_run:
        gmail = None
    else:
        gmail = get_services(config)
        if gmail is None and not args.dry_run:
            print("[ERROR] Gmail auth failed — token missing or invalid.")
            print("  Fix: re-run OAuth locally, then upload credentials/token-om.json")
            conn.close()
            sys.exit(1)

    dispatch_ok = True  # set False on meaningful failures

    if args.redispatch_incident:
        try:
            iid = int(args.redispatch_incident.strip())
        except ValueError:
            print("[ERROR] --redispatch-incident expects a single integer, "
                  "e.g. --redispatch-incident 32")
            conn.close()
            sys.exit(1)
        redispatch_incident(gmail, conn, config, iid, dry_run=args.dry_run)
    elif args.dispatch_incident:
        try:
            ids = [int(x.strip()) for x in args.dispatch_incident.split(",")]
        except ValueError:
            print("[ERROR] --dispatch-incident expects comma-separated integers, "
                  "e.g. --dispatch-incident 32,33")
            conn.close()
            sys.exit(1)
        drafts = force_dispatch_incidents(gmail, conn, config,
                                          ids, dry_run=args.dry_run)
        if not args.dry_run and drafts == 0:
            dispatch_ok = False
    else:
        if args.type in ("hp", "all"):
            dispatch_high_priority(gmail, conn, config,
                                   dry_run=args.dry_run)

        if args.type in ("batch", "all"):
            dispatch_batch_summary(gmail, conn, config,
                                   dry_run=args.dry_run)
            dispatch_hp_status_summary(gmail, conn, config,
                                       dry_run=args.dry_run)

        if args.type in ("escalation", "all"):
            dispatch_escalations(gmail, conn, config, dry_run=args.dry_run)

    print_dispatch_summary(conn, config, dry_run=args.dry_run)

    if not args.dry_run:
        save_db(conn)
        if dispatch_ok:
            print("\n[OK] Dispatch complete -- database saved.")
        else:
            print("\n[FAIL] Dispatch requested but no drafts were created -- see errors above.")
        HEALTH.print_summary()
        code = _exit_code(dispatch_ok)
        if code:
            sys.exit(code)
    else:
        conn.close()
        print("\n[DRY RUN] -- no Gmail calls made.")

from core.logging_config import configure_logging
from core.email_subject import internal_subject
configure_logging()

if __name__ == "__main__":
    main()