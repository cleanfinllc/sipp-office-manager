"""
4_monitor_threads.py -- Monitor Gmail vendor reply threads for O&M incidents.

Runs at 2 PM daily (after 3_dispatch.py's morning run). For every DISPATCHED or
PARTS_PENDING incident that has a gmail_thread_id, fetches the thread and scans
all messages received after the initial dispatch for:

  1. ANY REPLY       -> updates last_vendor_reply_at (stops no-reply escalation clock)
  2. QUOTE SIGNAL    -> dollar amount detected -> records quote_amount_usd,
                       creates approval draft to admin, moves to PARTS_PENDING
  3. COMPLETION      -> completion keywords detected -> sets vendor_confirmed=1,
                       vendor_confirmed_at, moves to VENDOR_CONFIRMED

Approval drafts (any $ content) are ALWAYS Gmail drafts regardless of mode.
Completion is advisory -- 2_triage.py still requires ae_normal_at before PENDING_CLOSEOUT.

Usage:
  python scripts\\4_monitor_threads.py           # scan all open threads
  python scripts\\4_monitor_threads.py --dry-run # parse and print, no DB writes
  python scripts\\4_monitor_threads.py --incident 42  # single incident
"""

import sys
import os
import json
import argparse
import base64
import re
import logging
from datetime import datetime

def _parse_dt(dt_str):
    """Strip tzinfo from DB ISO strings so arithmetic with datetime.now() is safe."""
    if not dt_str:
        return None
    dt = datetime.fromisoformat(str(dt_str))
    return dt.replace(tzinfo=None) if dt.tzinfo else dt

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))
sys.path.insert(0, PROJECT_ROOT)

# Optional LLM helper. The file is ``llm-helper.py`` (hyphen), which ``import
# llm_helper`` can never find — that import always failed and every LLM tier
# below was silently dead. Loaded by path now; the loader logs which path is on.
from core.script_loader import try_load_script  # noqa: E402
from core.mail_text import (  # noqa: E402
    strip_quoted_history, vendor_for_sender, vendor_identity,
)
from core.run_health import RunHealth  # noqa: E402
from core.db_items import deliver_once  # noqa: E402
from core.outbound_mail import outbound_settings  # noqa: E402
_oh = try_load_script(os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm-helper.py"),
                      "llm_helper", what="O&M LLM helper")
_LLM_OK = _oh is not None

# Load business config
from core.config_loader import get_config, module_config_path
from core.gemini_helper import call_gemini_json
from core.prompts import render as render_prompt
from db.connection import get_connection
CONFIG = get_config()
FROM_EMAIL = CONFIG.admin_email
# Quote-approval and completion notices go to the notification address
# (Acme: the operations@ group, so either operator can approve a quote).
from core.mail_recipients import internal_report_greeting, internal_report_to
NOTICE_TO = internal_report_to() or FROM_EMAIL

# -- Signal keyword lists ------------------------------------------------------

QUOTE_KEYWORDS = [
    "quote", "estimate", "proposal", "cost estimate", "pricing",
    "price for", "the cost will be", "parts cost", "labor cost",
    "total cost", "total amount", "invoice", "bill", "charges",
]

COMPLETION_KEYWORDS = [
    "complete", "completed", "done", "finished", "repaired", "resolved",
    "fixed", "replaced", "restored", "tested", "operational",
    "up and running", "back online", "back up", "work order complete",
    "work complete", "job complete", "site visit complete",
    "inverter is online", "inverter online", "producing",
    "closed out", "close out",
]

# Regex for dollar amounts: $1,234.56 or $1234 or $ 500
RE_DOLLAR = re.compile(r"\$\s*([\d,]+(?:\.\d{1,2})?)")

#: The approval threshold our own dispatch email states ("All cost items over
#: $500 require written approval"). Every reply that quotes that email
#: contains the number, so it is never evidence of a quote.
DISPATCH_APPROVAL_THRESHOLD = 500.0

#: Sentences of our own dispatch/escalation boilerplate. Quoted history is cut
#: by strip_quoted_history; this is the second line of defence for clients that
#: inline the text without a quote marker.
_RE_DISPATCH_BOILERPLATE = re.compile(
    r"(important:\s*)?all cost items over \$\s*[\d,]+ require written approval"
    r"[^.]*\.(\s*please do not order parts[^.]*\.)?"
    r"|\(?please provide a written quote before ordering\)?",
    re.IGNORECASE)

#: Words that turn "completed" into its opposite or into a future event. Looked
#: for in the clause BEFORE the keyword (back to the last sentence break).
_RE_NEGATION = re.compile(
    r"\b(not|no|never|none|cannot|unable|isn't|wasn't|weren't|hasn't|haven't|"
    r"hadn't|aren't|won't|can't|couldn't|didn't|until|once|when|before|after|if|"
    r"unless|pending|awaiting|waiting|will|would|should|shall|going to|to be|"
    r"expected to|plan to|plans to|need to|needs to|still)\b|n't\b",
    re.IGNORECASE)


def _kw_regex(keywords):
    return re.compile(
        r"\b(?:" + "|".join(re.escape(k) for k in sorted(keywords, key=len, reverse=True))
        + r")\b", re.IGNORECASE)


_RE_QUOTE_KW = _kw_regex(QUOTE_KEYWORDS)
_RE_COMPLETION_KW = _kw_regex(COMPLETION_KEYWORDS)


def clean_reply_text(text):
    """The vendor's NEW words only: no quoted history, no echo of our dispatch."""
    return _RE_DISPATCH_BOILERPLATE.sub(" ", strip_quoted_history(text or "")).strip()

# -- Config + DB ---------------------------------------------------------------

def open_db():
    return get_connection("om")

def save_db(conn):
    conn.commit()
    conn.close()

# -- Gmail auth ----------------------------------------------------------------

def get_gmail_service(config):
    """Mail provider for thread monitoring (backlog W9.4).

    get_mail_provider honours the tenant.json backend switch; purpose="om"
    resolves the O&M mailbox. Token lookup mirrors the old get_email_client:
    token-om.json then credentials.json.
    """
    from core.providers.mail import get_mail_provider
    return get_mail_provider(purpose="om")

# -- Message decoding ----------------------------------------------------------

def _decode_part(part):
    data = part.get("body", {}).get("data", "")
    if not data:
        return ""
    raw = base64.urlsafe_b64decode(data + "==")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")

def _thread_text(msg):
    """Plain text for a thread message dict, both providers.

    W11.1: MicrosoftProvider.get_thread returns per-message ``body`` (already
    decoded plain text) plus ``from``/``date``. Gmail still returns its full
    payload tree, so accept either shape — never a silent empty for Graph.
    """
    body = msg.get("body")
    if isinstance(body, str) and body:
        return body.strip()
    return extract_text(msg.get("payload", {}))


def extract_text(payload):
    """Recursively extract plain text from a message payload."""
    mime = payload.get("mimeType", "")
    parts = payload.get("parts", [])

    if not parts:
        text = _decode_part(payload)
        if "html" in mime:
            text = re.sub(r"<[^>]+>", " ", text)
            text = re.sub(r"\s+", " ", text)
        return text.strip()

    plain = ""
    for p in parts:
        if p.get("mimeType") == "text/plain":
            plain += _decode_part(p)
        elif p.get("mimeType", "").startswith("multipart"):
            plain += extract_text(p)
    if not plain:
        for p in parts:
            if p.get("mimeType") == "text/html":
                t = _decode_part(p)
                plain += re.sub(r"<[^>]+>", " ", t)

    return re.sub(r"\s+", " ", plain).strip()

def get_header(msg, name):
    """Header lookup on a thread message dict — Gmail payload or Graph flat."""
    if isinstance(msg, dict) and msg.get("payload") is not None:
        for h in msg["payload"].get("headers", []):
            if h["name"].lower() == name.lower():
                return h["value"]
        return ""
    # Graph shape (W11.1): from/date are flat keys.
    if name.lower() == "from":
        return msg.get("from", "") or ""
    if name.lower() == "date":
        return msg.get("date", "") or ""
    return ""

def msg_timestamp(msg):
    """Return ISO timestamp for a thread message dict — either provider."""
    ts_ms = int(msg.get("internalDate", 0))
    if ts_ms:
        return datetime.fromtimestamp(ts_ms / 1000).isoformat()
    date_raw = msg.get("date") or ""
    if date_raw:
        try:
            return datetime.fromisoformat(str(date_raw).replace("Z", "+00:00")).isoformat()
        except ValueError:
            pass
    return datetime.now().isoformat()

# -- Signal detection ----------------------------------------------------------

def _detect_quote_keywords(text):
    """Keyword-list fallback for detect_quote (used when LLM unavailable)."""
    has_quote_keyword = bool(_RE_QUOTE_KW.search(text))
    amounts = RE_DOLLAR.findall(text)
    if not amounts:
        return False, None
    parsed = []
    for a in amounts:
        try:
            parsed.append(float(a.replace(",", "")))
        except ValueError:
            pass
    parsed = [v for v in parsed if not _is_threshold_echo(v)]
    if not parsed:
        return False, None
    if has_quote_keyword or max(parsed) >= 100:
        return True, max(parsed)
    return False, None


def _is_threshold_echo(amount):
    return amount is not None and abs(float(amount) - DISPATCH_APPROVAL_THRESHOLD) < 0.005


def _detect_completion_keywords(text):
    """Keyword-list fallback for detect_completion (used when LLM unavailable).

    Whole words only ("done" is not in "abandoned"), and a keyword preceded in
    its own clause by a negation or a future marker does not count: "not yet
    completed" and "will be completed Friday" are not completions.
    """
    for m in _RE_COMPLETION_KW.finditer(text or ""):
        clause = re.split(r"[.;:!?\n]", text[:m.start()])[-1]
        if _RE_NEGATION.search(clause[-60:]):
            continue
        return True
    return False

def detect_quote(text):
    """
    Returns (True, amount) if a vendor quote/invoice is detected.

    Primary path: LLM semantic analysis (more robust against reply-chain noise
    and paraphrases that keyword lists miss).
    Fallback: keyword + dollar-amount regex (used when LLM is not running).
    """
    if _LLM_OK:
        try:
            result = _oh.analyse_vendor_reply(text)
            if result is not None:
                has_quote = _coerce_bool(result.get("has_quote"))
                amount = _coerce_amount(result.get("quote_amount"))
                if _is_threshold_echo(amount):
                    # The figure the model found is our own approval threshold.
                    return False, None
                if has_quote and amount is None:
                    # A quote the model could not put a number on cannot feed an
                    # approval draft ("${amount:,.2f}" raised on None) — try the
                    # keyword path for the figure, else treat as no quote.
                    kw_found, kw_amount = _detect_quote_keywords(text)
                    return (True, kw_amount) if kw_found and kw_amount else (False, None)
                return has_quote, amount
        except Exception:
            pass
    return _detect_quote_keywords(text)


def _coerce_bool(value):
    """LLMs return booleans as "false" / "no" strings as often as real bools."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return bool(value)


def _coerce_amount(value):
    """float or None; never raises. LLMs return numbers as strings, nulls, "N/A"."""
    from core.money import parse_amount
    amt = parse_amount(value)
    return float(amt) if amt is not None and amt > 0 else None

def detect_completion(text):
    """
    Returns True if vendor reply indicates work is complete.

    Primary path: LLM semantic analysis.
    Fallback: keyword list.
    """
    if _LLM_OK:
        try:
            result = _oh.analyse_vendor_reply(text)
            if result is not None:
                return _coerce_bool(result["is_complete"])
        except Exception:
            pass
    return _detect_completion_keywords(text)

def is_from_vendor(msg, vendor_email, vendor=None):
    """Return True only if sender is the vendor (not us).

    A reply relayed through our own Google Group arrives as ``'Acme Pest'
    via Operations <operations@<our-domain>>`` — our domain, their name. The old
    "our domain in From => not the vendor" rule dropped every such reply, so the
    monitor never saw them. With the vendor row known, the relay's original name
    is matched (core.mail_text.vendor_for_sender); without it the old rule holds.
    """
    from_header = get_header(msg, "from")
    from_lower = from_header.lower()
    our_domain  = FROM_EMAIL.split("@")[-1].lower()
    if vendor is not None:
        ident = vendor_identity(_row_get(vendor, "vendor_id"),
                                _row_get(vendor, "company_name"),
                                _row_get(vendor, "dispatch_email") or vendor_email,
                                _row_get(vendor, "specialty", ""))
        if vendor_for_sender(from_header, [ident]) is not None:
            return True
    if our_domain in from_lower:
        return False
    if not vendor_email:
        return True   # no vendor email known — accept any non-SIPP reply
    vendor_domain = vendor_email.split("@")[-1].lower() if "@" in vendor_email else ""
    if not vendor_domain:
        return True   # vendor email has no domain part — accept non-SIPP
    return vendor_domain in from_lower


def _row_get(row, key, default=None):
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v

def classify_vendor_reply(text: str, config: dict) -> str:
    """Use Gemini to classify vendor reply intent. Returns label string."""
    # Prompt text is tracked config (config/prompts/om_vendor_reply_classify.md);
    # the reply is untrusted vendor mail and only ever a variable value.
    prompt = render_prompt("om_vendor_reply_classify", reply_text=text[:1200])
    try:
        result = call_gemini_json(prompt, "classify_vendor_reply")
        label = result.get("label") if isinstance(result, dict) else None
        if label not in ("no_response", "acknowledged", "committed", "resolved"):
            return "unknown"
        return label
    except Exception:
        # A classifier outage is not a verdict. Calling it "acknowledged" made an
        # out-of-office count as a vendor reply and stop the no-reply clock.
        return "unknown"

# -- Approval draft composer ---------------------------------------------------

def compose_approval_draft(incident, vendor, quote_amount, vendor_reply_text, config):
    """Draft approval request to admin for a vendor quote."""
    prefix    = config.get("mode", "test")
    prefix    = config["email"].get("test_subject_prefix", "[TEST] ") \
                if prefix == "test" else ""
    today     = datetime.now().strftime("%Y-%m-%d")
    site_name = incident["ae_site_name"]
    inv_name  = incident["ae_inverter_name"]
    vname     = vendor["company_name"] if vendor else "Vendor"
    admin_name = internal_report_greeting() or CONFIG.admin_name

    subject = (f"{prefix}APPROVAL NEEDED: Quote ${quote_amount:,.2f} -- "
               f"{vname} -- {site_name} -- {today}")

    # Truncate vendor reply for context
    reply_preview = vendor_reply_text[:800].strip()
    if len(vendor_reply_text) > 800:
        reply_preview += "\n[... truncated ...]"

    body = f"""{admin_name},

A vendor quote has been received and requires your approval before work proceeds.

----------------------------------------
QUOTE DETAILS
----------------------------------------
Site:           {site_name}
Inverter:       {inv_name}
Fault:          {incident['fault_type'] or '--'}
Vendor:         {vname}
Quote Amount:   ${quote_amount:,.2f}
Received:       {today}
Incident ID:    {incident['incident_id']}
----------------------------------------

VENDOR MESSAGE PREVIEW:
{reply_preview}

----------------------------------------
ACTION REQUIRED
----------------------------------------
To APPROVE: Reply to the vendor's original email thread and authorize the work.
To REJECT:  Reply to the vendor declining the quote and request alternatives.

The vendor has been instructed not to proceed without written approval.

{CONFIG.company_name} O&M Manager
"""
    return subject, body

def compose_completion_notification(incident, vendor, config):
    """Draft completion notification to admin."""
    prefix    = config.get("mode", "test")
    prefix    = config["email"].get("test_subject_prefix", "[TEST] ") \
                if prefix == "test" else ""
    today     = datetime.now().strftime("%Y-%m-%d")
    site_name = incident["ae_site_name"]
    inv_name  = incident["ae_inverter_name"]
    vname     = vendor["company_name"] if vendor else "Vendor"
    admin_name = internal_report_greeting() or CONFIG.admin_name

    subject = (f"{prefix}VENDOR CONFIRMED: Work Complete -- "
               f"{site_name} -- {inv_name} -- {today}")

    detected  = (incident["detected_at"] or "")[:10]
    dispatched = (incident["dispatch_email_sent_at"] or "")[:10]

    body = f"""{admin_name},

The vendor has confirmed completion of work. Please verify in AlsoEnergy
that the inverter is back online, then close the incident in the O&M Console.

----------------------------------------
INCIDENT SUMMARY
----------------------------------------
Site:           {site_name}
Inverter:       {inv_name}
Fault:          {incident['fault_type'] or '--'}
Vendor:         {vname}
Detected:       {detected}
Dispatched:     {dispatched}
Vendor Confirmed: {today}
Incident ID:    {incident['incident_id']}
----------------------------------------

CLOSE-OUT CHECKLIST:
  [ ] AlsoEnergy shows Normal for this inverter in daily brief
  [ ] Invoice received and filed to Invoices/OM - [Project] - {vname} (GDrive)
  [ ] Mark incident closed in the O&M Console dashboard

{CONFIG.company_name} O&M Manager
"""
    return subject, body

# -- Gmail helpers -------------------------------------------------------------

def _encode_message(msg):
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()

def draft_email(gmail, to, subject, body, thread_id=None):
    """Save a draft via MailProvider (W9.4). Returns (draft_id, message_id).

    ``thread_id`` is accepted for call-site compatibility but deliberately NOT
    passed to the provider: feeding a threadId back into drafts().create
    produces a malformed draft (empty To/body) that 404s once sent — see
    3-dispatch.py:1157.
    """
    draft = gmail.create_draft(to=to, subject=subject, body=body)
    return draft.draft_id, draft.message_id

def log_dispatch(conn, incident_id, action, mode, to_email, subject,
                 gmail_message_id=None, gmail_draft_id=None, notes=None):
    conn.execute("""
        INSERT INTO dispatch_log
            (incident_id, action, mode, to_email, subject,
             gmail_message_id, gmail_draft_id, notes)
        VALUES (?,?,?,?,?,?,?,?)
    """, (incident_id, action, mode, to_email, subject,
          gmail_message_id, gmail_draft_id, notes))

# -- Thread ID recovery ---------------------------------------------------------

# Stale-draft-thread recovery lives in core/gmail_thread_ids.py — ONE
# definition, shared with 3-dispatch.py. Both files carried verbatim copies
# until 2026-08-17 and the two _recover_thread_id copies had already drifted;
# the draft-id pattern also had to be widened to signed ids (r-<digits>) in
# both places at once. Same rule as core/inverter_names.py and core/gcp_jobs.py.
from core.gmail_thread_ids import (  # noqa: E402
    is_stale_thread_error as _is_stale_thread_error,
    record_recovered_thread,
    recover_thread_id as _core_recover_thread_id,
)


def _recover_thread_id(gmail, conn, incident):
    return _core_recover_thread_id(gmail, conn, incident, indent="    ")


def _relink_lost_threads(gmail, conn) -> int:
    """Re-attach open tickets whose thread id was lost (NULL) to their sent thread.

    Earlier runs cleared a ticket's id to NULL whenever its dispatch draft was
    not sent yet, and the monitor selects only tickets WITH a thread id — so
    once cleared, a ticket was never looked at again, even after the human sent
    the draft. Seven of fourteen dispatched tickets were in that state on
    2026-10-01. Recovery searches by the ticket's own dispatch subject.
    """
    rows = conn.execute("""
        SELECT * FROM incident_tracker
        WHERE status IN ('DISPATCHED', 'PARTS_PENDING', 'VENDOR_CONFIRMED')
          AND gmail_thread_id IS NULL
    """).fetchall()
    relinked = 0
    for inc in rows:
        recovered = _recover_thread_id(gmail, conn, inc)
        if recovered:
            record_recovered_thread(conn, inc, None, recovered)
            relinked += 1
            logging.info(f"    Re-linked incident {inc['incident_id']} to its sent "
                         f"thread {recovered[:16]}...")
    if relinked:
        conn.commit()
    return relinked


# -- Core: scan one thread -----------------------------------------------------

def _fetch_thread(gmail, conn, incident, thread_id):
    """Fetch the thread for ``incident``. Returns ``(thread, thread_id, state)``.

    ``state`` is ``"ok"``, ``"unsent"`` (the dispatch draft was never sent — a
    routine outcome, nothing to scan) or ``"error"`` (a fetch that failed; the
    caller counts it, because "could not look" is not "no reply").
    """
    try:
        return gmail.get_thread(thread_id), thread_id, "ok"
    except Exception as e:
        err_str = str(e)

        # A 404 here is EXPECTED and fully handled, not a failure: the stored id
        # was a draft-only thread (the dispatch draft was never sent, or it was
        # sent — minting a new thread id — or deleted). Recover the real sent
        # thread by subject, else leave it. Log it as a routine outcome
        # WITHOUT error wording / the raw HttpError dump, so the run reviewer
        # doesn't flag a handled condition as a HIGH-risk false-positive failure.
        if _is_stale_thread_error(err_str, thread_id):
            recovered = _recover_thread_id(gmail, conn, incident)
            if recovered:
                logging.info(f"    Thread id changed (draft sent) — recovered {recovered[:16]}... (updating DB)")
                record_recovered_thread(conn, incident, thread_id, recovered)
                conn.commit()
                try:
                    return gmail.get_thread(recovered), recovered, "ok"
                except Exception as e2:
                    logging.info(f"    (!) Re-fetch failed after recovery: {e2}")
                    return None, thread_id, "error"
            # No sent thread exists yet (dispatch draft not sent). Keep the draft
            # id: clearing it to NULL is what made recovery impossible once the
            # draft WAS sent (see _relink_lost_threads).
            logging.info(f"    Dispatch draft for incident"
                         f" {incident['incident_id']} not sent yet — thread skipped")
            return None, thread_id, "unsent"
        # Genuine, unexpected fetch failure — keep loud so it gets flagged.
        logging.error(f"    (!) Thread fetch error (id={thread_id}): {e}")
        return None, thread_id, "error"


def _blank_signals():
    return {
        "replied":          False,
        "reply_at":         None,
        "quote_detected":   False,
        "quote_amount":     None,
        "completion":       False,
        "completion_at":    None,
        "new_reply_count":  0,
        "fetch_error":      False,
        "unknown_count":    0,
        "draft_failures":   [],
    }


def scan_thread(gmail, conn, incident, config, dry_run=False, siblings=()):
    """
    Fetch the Gmail thread for this incident and scan all vendor replies.
    Returns dict with detected signals.

    ``siblings`` are the OTHER open tickets that share this thread (one vendor
    visit, several tickets). The thread is scanned once; the signals apply to
    every ticket, but the approval / completion drafts are created once, for the
    primary — six tickets on one thread used to get six drafts for one quote.
    """
    thread_id    = incident["gmail_thread_id"]
    dispatch_msg = incident["gmail_message_id"]
    mode         = config.get("mode", "test")
    signals      = _blank_signals()

    vendor = conn.execute(
        "SELECT * FROM vendor_contacts WHERE vendor_id=?",
        (incident["vendor_id"],)
    ).fetchone() if incident["vendor_id"] else None

    vendor_email = vendor["dispatch_email"] if vendor else None

    thread, thread_id, state = _fetch_thread(gmail, conn, incident, thread_id)
    if state != "ok":
        signals["fetch_error"] = state == "error"
        return signals

    messages = thread.get("messages", [])

    # Find the dispatch message index so we only look at LATER messages
    dispatch_index = 0
    for i, msg in enumerate(messages):
        if msg["id"] == dispatch_msg:
            dispatch_index = i
            break

    vendor_messages = []
    for msg in messages[dispatch_index + 1:]:
        if is_from_vendor(msg, vendor_email, vendor):
            vendor_messages.append(msg)

    if incident["last_vendor_reply_at"]:
        # We've seen replies before -- only look at messages newer than that
        last_seen_ts = _parse_dt(incident["last_vendor_reply_at"])
        vendor_messages = [
            m for m in vendor_messages
            if _parse_dt(msg_timestamp(m)) > last_seen_ts
        ]

    if not vendor_messages:
        return signals

    # Classify each reply — filter out OOO/auto-ack before treating as a real
    # response. Text is the vendor's NEW words only: quoted history carries our
    # own dispatch ("written quote", "over $500"), which is not their reply.
    meaningful_messages = []
    for msg in vendor_messages:
        text = clean_reply_text(_thread_text(msg))
        label = classify_vendor_reply(text, config)
        if label == "unknown":
            # Classifier outage: neither a reply nor an auto-reply. Leave the
            # reply clock alone; the message is looked at again next run.
            signals["unknown_count"] += 1
            logging.info("    (!) Reply could not be classified — left for the next run")
        elif label != "no_response":
            meaningful_messages.append((msg, text, label))
        else:
            logging.info("    (!) Reply classified as auto/OOO — not counting as vendor response")

    if not meaningful_messages:
        logging.info(f"    (!) {len(vendor_messages)} reply(s) not counted as a vendor response — escalation not suppressed")
        return signals

    signals["new_reply_count"] = len(meaningful_messages)
    signals["replied"]         = True
    signals["reply_at"]        = msg_timestamp(meaningful_messages[-1][0])

    # Analyse each meaningful vendor message
    full_text = ""
    for msg, text, label in meaningful_messages:
        full_text += " " + text

        # Completion check
        if detect_completion(text):
            signals["completion"]    = True
            signals["completion_at"] = msg_timestamp(msg)
            logging.info("    [OK] COMPLETION SIGNAL detected")

        # Quote check (only if not already in PARTS_PENDING with a quote)
        if not incident["quote_amount_usd"]:
            is_quote, amount = detect_quote(text)
            if is_quote:
                signals["quote_detected"] = True
                signals["quote_amount"]   = amount
                logging.info(f"    [$] QUOTE DETECTED: ${amount:,.2f}")

    # -- Apply signals --------------------------------------------------------

    if dry_run:
        if signals["replied"]:
            logging.info(f"    [DRY] Would update last_vendor_reply_at={signals['reply_at'][:16]}")
        if signals["quote_detected"]:
            logging.info(f"    [DRY] Would create approval draft for ${signals['quote_amount']:,.2f}")
        if signals["completion"]:
            logging.info("    [DRY] Would set vendor_confirmed=1")
        return signals

    # Drafts FIRST, state second. The quote used to be written before its
    # approval draft, so a failed draft was never retried (quote_amount_usd was
    # already set, and the whole block is gated on it being empty). Now a draft
    # that fails leaves the ticket exactly as it was — including the reply
    # clock, because the next run filters on "newer than last_vendor_reply_at"
    # and would otherwise never look at this message again.
    members = [incident] + [s for s in siblings if s["incident_id"] != incident["incident_id"]]

    needs_approval = (signals["quote_detected"]
                      and any(not m["quote_amount_usd"] and not m["approval_draft_created"]
                              for m in members))
    # Admin notices (approval needed / work complete) go to the admin, never to
    # the vendor. Under outbound_email.delivery.om_admin_notice = "send" they
    # arrive as internal mail instead of sitting in Drafts. Either way the
    # QUOTE is approved by a person; nothing here tells a vendor to proceed.
    notice_how = "notify" if outbound_settings().sends("om_admin_notice") else "draft"
    if needs_approval:
        try:
            subj, body = compose_approval_draft(
                incident, vendor, signals["quote_amount"], full_text, config)
            deliver_once(
                conn, gmail, incident["incident_id"], "approval_draft",
                to=NOTICE_TO, subject=subj, body=body, mode=mode,
                how=notice_how, sign_body=False,
                reuse_created_within_hours=24,
                notes=f"Quote ${signals['quote_amount']:,.2f} from "
                      f"{vendor['company_name'] if vendor else 'vendor'}")
            logging.info(f"    [LIST] Approval {notice_how} to admin (${signals['quote_amount']:,.2f})")
        except Exception as e:
            signals["draft_failures"].append(f"approval draft for incident "
                                             f"{incident['incident_id']}: {e}")
            logging.error(f"    (!) Approval draft error: {e}")

    needs_completion = (signals["completion"]
                        and any(not m["vendor_confirmed"] for m in members))
    if needs_completion:
        try:
            subj, body = compose_completion_notification(incident, vendor, config)
            deliver_once(
                conn, gmail, incident["incident_id"], "completion_draft",
                to=NOTICE_TO, subject=subj, body=body, mode=mode,
                how=notice_how, sign_body=False,
                reuse_created_within_hours=24,
                notes="Vendor completion signal detected")
            logging.info(f"    [LIST] Completion notification {notice_how} to admin")
        except Exception as e:
            signals["draft_failures"].append(f"completion draft for incident "
                                             f"{incident['incident_id']}: {e}")
            logging.error(f"    (!) Completion draft error: {e}")

    if signals["draft_failures"]:
        # Hold every state change; see the comment above.
        return signals

    for m in members:
        updates = {}
        if signals["replied"]:
            updates["last_vendor_reply_at"] = signals["reply_at"]
            # Store the highest-quality label seen across all meaningful replies
            updates["vendor_reply_quality"] = next(
                (lbl for _, _, lbl in reversed(meaningful_messages)
                 if lbl in ("resolved", "committed", "acknowledged")),
                "acknowledged")

        # Quote -> PARTS_PENDING (its approval draft already exists)
        if signals["quote_detected"] and not m["quote_amount_usd"]:
            updates["quote_amount_usd"]  = signals["quote_amount"]
            updates["quote_detected_at"] = signals["reply_at"] or datetime.now().isoformat()
            if m["status"] in ("DISPATCHED", "MONITORING"):
                updates["status"] = "PARTS_PENDING"
            if not m["approval_draft_created"]:
                updates["approval_draft_created"] = 1

        # Completion -> VENDOR_CONFIRMED (its notification draft already exists)
        if signals["completion"] and not m["vendor_confirmed"]:
            updates["vendor_confirmed"]    = 1
            updates["vendor_confirmed_at"] = (signals["completion_at"] or
                                              datetime.now().isoformat())
            if m["status"] not in ("PENDING_CLOSEOUT", "CLOSED"):
                updates["status"] = "VENDOR_CONFIRMED"

        if updates:
            updates["updated_at"] = datetime.now().isoformat()
            set_clause = ", ".join(f"{k}=?" for k in updates)
            conn.execute(
                f"UPDATE incident_tracker SET {set_clause} WHERE incident_id=?",
                list(updates.values()) + [m["incident_id"]]
            )
    conn.commit()

    return signals

# -- Logging + Summary Email ---------------------------------------------------

def _load_om_config():
    """Load om-config.json, config/local/ copy first."""
    config_path = module_config_path("om-manager", "om-config.json")
    with open(config_path) as f:
        return json.load(f)

def setup_logging(om_config):
    """Set up logging with truncated file handler + console."""
    logs_dir = os.path.join(os.path.dirname(SCRIPT_DIR),
                            om_config["paths"].get("logs_dir", "logs"))
    os.makedirs(logs_dir, exist_ok=True)
    log_path = os.path.join(logs_dir,
                            f"{datetime.now().strftime('%Y-%m-%d')}_thread_monitor.log")

    # Attach a truncated file handler so the run log is actually written and the
    # summary email's Run Log section is populated. The console handler comes from
    # core.logging_config.configure_logging(); this file handler mirrors every
    # logging.* line in a plain, emailable form (mode="w" truncates at run start).
    _fh = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    _fh.setLevel(logging.INFO)
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s  %(message)s"))
    logging.getLogger().addHandler(_fh)
    return log_path

def _send_summary_email(om_config, log_path, stats, dry_run):
    """Send thread monitor summary email with Run Log section."""
    try:
        gmail = get_gmail_service(om_config)
    except Exception as e:
        logging.warning(f"Could not authenticate Gmail for summary email: {e}")
        return

    # Read log content (truncated at start of this run)
    log_content = ""
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            log_content = f.read()
    except Exception:
        pass

    now_str = datetime.now().strftime("%B %d, %Y %H:%M")
    today_iso = datetime.now().strftime("%Y-%m-%d")
    prefix = om_config["email"].get("test_subject_prefix", "") if om_config.get("mode") == "test" else ""
    dry_tag = " [DRY RUN]" if dry_run else ""
    subject = internal_subject(f"{prefix}O&M Thread Monitor Report -- {today_iso}{dry_tag}")

    # Summary KPIs
    kpi_html = f"""
    <table border="1" cellpadding="6" cellspacing="0"
           style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:13px">
      <tr style="background:#f0f0f0">
        <th>Threads Scanned</th><th>Vendor Replies</th>
        <th>Quotes Detected</th><th>Completions</th><th>Waiting</th>
      </tr>
      <tr style="text-align:center">
        <td>{stats['scanned']}</td>
        <td>{stats['replied']}</td>
        <td>{stats['quotes']}</td>
        <td>{stats['completions']}</td>
        <td>{stats['no_reply']}</td>
      </tr>
    </table>"""

    # Pending AE section
    pending_html = ""
    if stats.get("pending_ae"):
        rows = ""
        for r in stats["pending_ae"]:
            rows += f"""<tr>
              <td>{r['ae_site_name'][:35]}</td>
              <td>{r['ae_inverter_name'][:28]}</td>
              <td>{str(r['vendor_confirmed_at'])[:10]}</td>
            </tr>"""
        pending_html = f"""
        <h3 style="color:#cc8800">Awaiting AE Normal Signal ({len(stats['pending_ae'])})</h3>
        <table border="1" cellpadding="6" cellspacing="0"
               style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:13px">
          <tr style="background:#f0f0f0"><th>Site</th><th>Inverter</th><th>Vendor Confirmed</th></tr>
          {rows}
        </table>"""

    # Run log in grey box
    from html import escape as _html_escape
    def _esc(s):
        return _html_escape(s)

    log_html = ""
    if log_content:
        log_html = f"""
        <h3>Run Log</h3>
        <pre style="background:#f8f8f8;padding:12px;border:1px solid #ddd;font-size:11px;
                    font-family:monospace;white-space:pre-wrap;max-height:500px;overflow-y:auto">{_esc(log_content)}</pre>"""

    body_html = f"""
    <html><body style="font-family:Arial,sans-serif;font-size:14px;color:#222">
    <h2 style="color:#1a4e8a">O&M Thread Monitor Report{dry_tag}</h2>
    <p>{now_str} &nbsp;|&nbsp; Mode: {om_config.get('mode', 'production').upper()}</p>

    <h3>Summary</h3>
    {kpi_html}

    {pending_html}

    {log_html}

    <p style="color:#888;font-size:12px;margin-top:24px">
      Sent automatically by O&M Thread Monitor (2 PM daily run).
    </p>
    </body></html>
    """

    to_email   = om_config["email"].get("weekly_report_recipient") or getattr(CONFIG, "notification_email", None) or CONFIG.admin_email
    from_email = om_config["email"].get("oauth_account")           or CONFIG.gmail.get("from_email", CONFIG.admin_email)

    # send_message applies internal_subject() (idempotent — subject already
    # prefixed above) and carries the HTML body structurally (W9.3).
    gmail.send_message(
        to=to_email,
        subject=subject,
        body=log_content or "(no log)",
        html_body=body_html,
        from_addr=from_email,
    )
    logging.info(f"Thread monitor email sent to {to_email}")

# -- Main ----------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="O&M -- Vendor reply thread monitor"
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Parse threads and print signals, no DB writes")
    parser.add_argument("--incident", type=str,
                        help="Monitor only this incident — accepts incident_id, "
                             "TKT-NNNNN, or UUID from dispatch_log")
    parser.add_argument("--no-email", action="store_true",
                        help="Skip summary email")
    args = parser.parse_args()

    om_config = _load_om_config()
    log_path  = setup_logging(om_config)
    mode      = om_config.get("mode", "test")

    logging.info("=" * 60)
    logging.info(f"O&M Thread Monitor  [mode={mode.upper()}]"
                 f"{'  [DRY RUN]' if args.dry_run else ''}")
    logging.info(f"Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logging.info("=" * 60)

    conn = open_db()

    # Fetch incidents to monitor
    if args.incident:
        ref = args.incident.strip()
        tkt_match = re.match(r'^TKT-(\d+)$', ref, re.IGNORECASE)
        uuid_match = re.match(
            r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
            ref, re.IGNORECASE
        )

        if tkt_match:
            target_id = int(tkt_match.group(1))
            logging.info(f"Resolved {ref} -> incident_id={target_id}")
        elif uuid_match:
            row = conn.execute(
                "SELECT incident_id FROM dispatch_log WHERE ticket_id::text = ? LIMIT 1",
                (ref.lower(),)
            ).fetchone()
            target_id = row["incident_id"] if row else None
            if target_id is None:
                logging.error(f"UUID {ref} not found in dispatch_log — no incidents to monitor")
            else:
                logging.info(f"Resolved UUID {ref[:8]}... -> incident_id={target_id}")
        else:
            target_id = int(ref)

        incidents = conn.execute(
            "SELECT * FROM incident_tracker WHERE incident_id=?",
            (target_id,)
        ).fetchall() if target_id else []
    else:
        if not args.dry_run:
            try:
                _relink_lost_threads(get_gmail_service(om_config), conn)
            except Exception as e:
                logging.warning(f"Lost-thread re-link skipped: {e}")
        incidents = conn.execute("""
            SELECT * FROM incident_tracker
            WHERE status IN ('DISPATCHED', 'PARTS_PENDING', 'VENDOR_CONFIRMED')
              AND gmail_thread_id IS NOT NULL
            ORDER BY dispatch_email_sent_at DESC
        """).fetchall()

    logging.info(f"Threads to monitor: {len(incidents)}")

    if not incidents:
        logging.info("Nothing to monitor -- no dispatched incidents with Gmail threads.")
        conn.close()
        # Still send email (empty report)
        stats = {"scanned": 0, "replied": 0, "quotes": 0,
                 "completions": 0, "no_reply": 0, "pending_ae": []}
        if not args.no_email:
            try:
                _send_summary_email(om_config, log_path, stats, args.dry_run)
            except Exception as e:
                logging.warning(f"Summary email failed: {e}")
        return

    gmail = get_gmail_service(om_config) if not args.dry_run else None

    # Counters
    replied_count    = 0
    quote_count      = 0
    completion_count = 0
    no_reply_count   = 0
    health = RunHealth("om_threads")

    # One thread, one scan. Tickets drafted together share a thread id; scanning
    # each separately made six tickets produce six approval drafts for one quote.
    scanned_threads: dict = {}
    for inc in incidents:
        scanned_threads.setdefault(inc["gmail_thread_id"], []).append(inc)

    for inc in incidents:
        site   = inc["ae_site_name"]
        device = inc["ae_inverter_name"]
        status = inc["status"]
        days_open = ""
        if inc["dispatch_email_sent_at"]:
            d = (datetime.now() -
                 _parse_dt(inc["dispatch_email_sent_at"])).days
            days_open = f"{d}d"

        logging.info(f"[{inc['incident_id']:4d}] {site[:35]} | {device[:28]}"
                     f" | {status} | {days_open}")

        if args.dry_run:
            logging.info(f"    thread_id: {inc['gmail_thread_id']}")
            logging.info(f"    last_reply: {inc['last_vendor_reply_at'] or 'none'}")
            logging.info(f"    vendor_confirmed: {inc['vendor_confirmed']}")
            logging.info(f"    quote_amount: {inc['quote_amount_usd']}")
            continue

        group = scanned_threads[inc["gmail_thread_id"]]
        if group[0]["incident_id"] != inc["incident_id"]:
            logging.info(f"    (scanned with TKT-{group[0]['incident_id']:05d}: same thread)")
            continue
        health.attempt()
        signals = scan_thread(gmail, conn, inc, om_config, dry_run=False,
                              siblings=group[1:])
        if signals.get("fetch_error"):
            health.fail(f"incident {inc['incident_id']}: thread fetch failed")
        for reason in signals.get("draft_failures") or []:
            health.side_effect_failed(reason)
        if signals.get("unknown_count"):
            health.degraded(f"incident {inc['incident_id']}: "
                            f"{signals['unknown_count']} reply(s) could not be classified")

        if signals.get("replied"):
            replied_count += 1
            n = signals.get("new_reply_count", 0)
            logging.info(f"    <- {n} new reply message(s)")
        else:
            no_reply_count += 1
            logging.info("    -- No new vendor replies")

        if signals.get("quote_detected"):
            quote_count += 1
        if signals.get("completion"):
            completion_count += 1

    # -- Summary ---------------------------------------------------------------
    logging.info("=" * 60)
    logging.info("Monitor Summary:")
    logging.info(f"  Threads scanned:       {len(incidents)}")
    logging.info(f"  New vendor replies:    {replied_count}")
    logging.info(f"  Quotes detected:       {quote_count}")
    logging.info(f"  Completion signals:    {completion_count}")
    logging.info(f"  No reply (waiting):    {no_reply_count}")

    # Show any VENDOR_CONFIRMED incidents waiting on AE Normal signal
    pending_ae = conn.execute("""
        SELECT ae_site_name, ae_inverter_name, vendor_confirmed_at
        FROM incident_tracker
        WHERE status           = 'VENDOR_CONFIRMED'
          AND ae_normal_at     IS NULL
          AND vendor_confirmed = 1
    """).fetchall()
    if pending_ae:
        logging.info(f"[PENDING] Vendor confirmed -- awaiting AE Normal signal ({len(pending_ae)}):")
        for r in pending_ae:
            logging.info(f"    {r['ae_site_name'][:35]} | {r['ae_inverter_name'][:28]}"
                         f" | vendor_confirmed_at={str(r['vendor_confirmed_at'])[:10]}")

    if not args.dry_run:
        save_db(conn)
        logging.info("[OK] Thread monitor complete -- database saved.")
    else:
        logging.info("[DRY RUN] -- no changes written.")

    conn.close()

    # Always send summary email
    stats = {
        "scanned":     len(incidents),
        "replied":     replied_count,
        "quotes":      quote_count,
        "completions": completion_count,
        "no_reply":    no_reply_count,
        "pending_ae":  [dict(r) for r in (pending_ae or [])],
    }
    if not args.no_email:
        try:
            _send_summary_email(om_config, log_path, stats, args.dry_run)
        except Exception as e:
            logging.warning(f"Summary email failed: {e}")

    logging.info(f"Log: {log_path}")
    logging.info("=" * 60)

    if not args.dry_run:
        health.print_summary()
        sys.exit(health.exit_code())

from core.logging_config import configure_logging
from core.email_subject import internal_subject
configure_logging()

if __name__ == "__main__":
    main()
