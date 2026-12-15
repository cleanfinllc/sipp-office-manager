# -*- coding: utf-8 -*-
"""
fetch_qbo_costs.py -- O&M costs from QuickBooks Online payments (cash basis).

Payments are Purchases (expense / check / card) plus BillPayments; a Bill-paid
cost is dated by its payment and split over the paid Bill's lines.
  1. Preventive Maintenance -- configured PM vendors, split by QBO Class (= LLC)
  2. Insurance              -- configured insurers, allocated by system kWDC
  3. Accounting / Admin     -- configured accountants, split equally across LLCs
  4. Every other payee      -- each (vendor, expense account) pair is classified
                               once by the LLM into om-config cost_types or
                               not_om (core/om_qbo_payees.py), then split by Class

Results are upserted into invoice_history with source='qbo'. A vendor QBO now
pays has its scanned PDF rows superseded (one source per vendor).

Auth: reuses qbo-creds.json from sibling AR Checker project.

Usage:
  python fetch-qbo-costs.py                      # full history (2021-01-01 to today)
  python fetch-qbo-costs.py --start 2025-01-01   # from a specific date
  python fetch-qbo-costs.py --dry-run            # print records, no DB writes
  python fetch-qbo-costs.py --census             # read-only picture of the book
  python fetch-qbo-costs.py --payee-types review # pairs waiting for a person
  python fetch-qbo-costs.py --set-payee-type "Vendor" "Account" "Panel Washing"
"""

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))

# Load business config
sys.path.insert(0, REPO_ROOT)
from core.config_loader import get_config, module_config_path
from core.prompts import render as render_prompt
from core.qbo_creds import save_creds
from core.qbo_query import qbo_query as _qbo_query
from core.run_health import RunHealth
from db.connection import get_connection
CONFIG = get_config()
COMPANY_NAME = CONFIG.company_name

TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"

# Vendor name fragments to match (case-insensitive), per cost type, from the
# tenant's om-config vendor_type_map (core/om_vendor_types.py). They used to be
# hardcoded vendor names here.
def _vendor_keywords(cost_type: str) -> list[str]:
    from core.om_vendor_types import vendor_keywords
    try:
        config = load_config()
    except (OSError, ValueError):
        config = {}
    return vendor_keywords(config, cost_type)

DEFAULT_START = "2021-01-01"

#: Days without a new QBO payment for a mapped cost type before the run is
#: DEGRADED. Override per tenant: om-config.json paths.qbo_max_gap_days.
QBO_MAX_GAP_DAYS = 90


def stale_cost_types(records, cost_types, config, today, max_gap_days=QBO_MAX_GAP_DAYS):
    """One message per cost type whose QBO costs have stopped arriving.

    Only types the tenant has mapped vendors to (vendor_type_map) are judged —
    an unmapped type legitimately returns nothing. A vendor the tenant lists in
    ``paths.qbo_ended_vendors`` (a contract that ended) still has its history
    fetched but no longer makes its type expected: when PM moved in-house, a
    silent PM vendor is the truth, not a missing input. Types reached only
    through classified payees are as-needed work and are never judged.
    Never raises on a bad date.
    """
    from core.om_vendor_types import vendor_keywords
    ended = {str(v).lower() for v in (config.get("paths") or {}).get("qbo_ended_vendors") or []}
    out = []
    for cost_type in cost_types:
        if not [k for k in vendor_keywords(config, cost_type) if k not in ended]:
            continue
        dates = sorted(str(r.get("txn_date") or "")[:10] for r in records
                       if r.get("cost_type") == cost_type and r.get("txn_date"))
        if not dates:
            out.append(f"QBO returned no {cost_type} payments at all — costs for the "
                       "mapped vendors are missing from the report")
            continue
        try:
            gap = (today - datetime.strptime(dates[-1], "%Y-%m-%d").date()).days
        except ValueError:
            continue
        if gap > max_gap_days:
            out.append(f"newest {cost_type} payment in QBO is {dates[-1]} ({gap} days ago, "
                       f"limit {max_gap_days}) — recent costs are missing from the report; "
                       "check how these vendors are now booked in QuickBooks")
    return out

COST_TYPE_PM         = "Preventative Maintenance"
COST_TYPE_INSURANCE  = "Insurance"
COST_TYPE_ACCOUNTING = "Accounting / Admin"

# ---------------------------------------------------------------------------
# Config and DB helpers
# ---------------------------------------------------------------------------

def load_config():
    path = module_config_path("om-manager", "om-config.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def open_db():
    return get_connection("om")

def save_db(conn):
    conn.commit()

def _creds_path(config):
    """CANONICAL location only (2026-06-12): credentials/qbo-creds.json.
    Multi-candidate resolution caused stale-twin drift — a fresh re-auth in
    one location was masked by an expired copy in another."""
    repo_root = os.path.normpath(os.path.join(PROJECT_ROOT, "..", ".."))
    return os.path.join(repo_root, "credentials", "qbo-creds.json")

# ---------------------------------------------------------------------------
# QBO OAuth2 token management (same pattern as AR Checker)
# ---------------------------------------------------------------------------

def _load_creds(config):
    path = _creds_path(config)
    if not os.path.exists(path):
        print(f"ERROR: qbo-creds.json not found at:\n  {path}")
        print("Run first:  python scripts\\setup_qbo_auth.py  (in\\ AR Checker project)")
        sys.exit(1)
    with open(path, encoding="utf-8") as f:
        return json.load(f), path

def _save_creds(creds, path):
    # core/qbo_creds.py also writes the rotation back to Secret Manager on a
    # real cloud runtime — without that, a refresh inside a Cloud Run job was
    # lost with the container and the whole QBO chain died (2026-08-21).
    save_creds(creds, path)

def _refresh_token(creds, path):
    credentials = base64.b64encode(
        f"{creds['client_id']}:{creds['client_secret']}".encode()
    ).decode()
    data = urllib.parse.urlencode({
        "grant_type":    "refresh_token",
        "refresh_token": creds["refresh_token"],
    }).encode()
    req = urllib.request.Request(
        TOKEN_URL,
        data=data,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type":  "application/x-www-form-urlencoded",
            "Accept":        "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            tokens = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        print(f"ERROR refreshing QBO token: {e.code} {body}")
        print("Re-authorise via AR Checker project: python scripts\\setup_qbo_auth.py")
        sys.exit(1)
    creds["access_token"]  = tokens["access_token"]
    creds["refresh_token"] = tokens.get("refresh_token", creds["refresh_token"])
    _save_creds(creds, path)
    print("  [token refreshed]")
    return creds

def get_access_token(config):
    creds, path = _load_creds(config)
    # Always refresh -- QBO access tokens expire in 1 hour; refresh tokens last 100 days
    creds = _refresh_token(creds, path)
    return creds["access_token"], creds["realm_id"]

# ---------------------------------------------------------------------------
# QBO API helpers
# ---------------------------------------------------------------------------

_PURCHASE_CACHE: dict = {}


def _fetch_purchases(realm_id, access_token, start_date, end_date):
    """Every Purchase in the window, fetched once per run.

    The PM, insurance and accounting fetchers filter the same list by vendor;
    each used to issue the identical full query itself.
    """
    key = (realm_id, start_date, end_date)
    if key not in _PURCHASE_CACHE:
        sql = (
            f"SELECT * FROM Purchase "
            f"WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' "
            f"ORDER BY TxnDate"
        )
        _PURCHASE_CACHE[key] = _qbo_query(realm_id, access_token, sql)
    return _PURCHASE_CACHE[key]

_BILL_PAYMENT_CACHE: dict = {}


def bill_payments_as_purchases(bill_payments, bills):
    """Each BillPayment, shaped like a Purchase, dated when the money left.

    Cash basis (decided 2026-12-01): a Bill-paid cost is dated by its
    BillPayment, never by the Bill — and counted once. The amount applied to
    each linked Bill is split over that Bill's expense lines pro rata, so the
    lines keep their Class (-> LLC) and expense account. The last line takes
    the rounding remainder so the parts sum to what was paid.

    Returns (records, unresolved): a payment linked to a Bill not in ``bills``
    is reported, never guessed.
    """
    by_id = {str(b.get("Id")): b for b in bills}
    out, unresolved = [], []
    for bp in bill_payments:
        for pl in bp.get("Line") or []:
            applied = float(pl.get("Amount") or 0)
            for lt in pl.get("LinkedTxn") or []:
                if lt.get("TxnType") != "Bill":
                    continue
                bill = by_id.get(str(lt.get("TxnId")))
                if bill is None:
                    unresolved.append(f"BillPayment {bp.get('Id')} -> Bill {lt.get('TxnId')}")
                    continue
                exp = [ln for ln in bill.get("Line") or []
                       if ln.get("DetailType") in ("AccountBasedExpenseLineDetail",
                                                   "ItemBasedExpenseLineDetail")
                       and float(ln.get("Amount") or 0) != 0]
                bill_total = sum(float(ln["Amount"]) for ln in exp)
                if not exp or bill_total == 0:
                    unresolved.append(f"BillPayment {bp.get('Id')} -> Bill {bill.get('Id')} "
                                      "has no expense lines")
                    continue
                lines, running = [], 0.0
                for i, ln in enumerate(exp):
                    if i == len(exp) - 1:
                        amt = round(applied - running, 2)
                    else:
                        amt = round(applied * float(ln["Amount"]) / bill_total, 2)
                        running += amt
                    lines.append({**ln, "Amount": amt})
                out.append({
                    "Id": f"BP{bp.get('Id')}-B{bill.get('Id')}",
                    "TxnDate": bp.get("TxnDate", ""),
                    "TotalAmt": round(applied, 2),
                    "EntityRef": bill.get("VendorRef") or bp.get("VendorRef") or {},
                    "Line": lines,
                })
    return out, unresolved


def drop_bank_recorded(bp_records, purchases, window_days=7):
    """BillPayments whose money the bank feed already recorded as a Purchase.

    The tenant pays every vendor by online bill pay at the bank; QBO is the
    ledger, fed by the bank. A Bill entered in QBO plus the bank line
    categorised as an Expense records ONE payment twice. The bank record wins:
    a BillPayment is dropped when a Purchase to the same vendor for the same
    total lies within ``window_days``. Each Purchase absorbs one payment.

    Returns (kept, dropped) — ``dropped`` lists the BillPayment ids.
    """
    from datetime import date as _date
    from core.om_qbo_payees import same_vendor

    def _d(s):
        try:
            return _date.fromisoformat((s or "")[:10])
        except ValueError:
            return None

    groups = {}
    for r in bp_records:
        groups.setdefault(str(r["Id"]).split("-B")[0], []).append(r)
    used, kept, dropped = set(), [], []
    for bp_id, recs in groups.items():
        total = round(sum(float(r.get("TotalAmt") or 0) for r in recs), 2)
        vendor = _payee(recs[0])
        when = _d(recs[0].get("TxnDate"))
        match = None
        for i, pu in enumerate(purchases):
            if i in used:
                continue
            pd = _d(pu.get("TxnDate"))
            if (pd and when and abs((pd - when).days) <= window_days
                    and abs(float(pu.get("TotalAmt") or 0) - total) < 0.01
                    and same_vendor(_payee(pu), vendor)):
                match = i
                break
        if match is None:
            kept.extend(recs)
        else:
            used.add(match)
            dropped.append(f"{bp_id} (= Purchase {purchases[match].get('Id')})")
    return kept, dropped


def _fetch_payments(realm_id, access_token, start_date, end_date, health=None):
    """Every vendor payment in the window: Purchases plus BillPayments.

    Purchases are the bank feed's record of online bill pay (the tenant makes
    no payment through QBO). A BillPayment the bank feed also recorded is
    dropped (``drop_bank_recorded``) so one payment is counted once.

    Fetched once per run and shared by every cost fetcher. A BillPayment's
    record id is ``BP<payment>-B<bill>`` so it can never collide with a
    Purchase id on the invoice_history key.
    """
    key = (realm_id, start_date, end_date)
    if key not in _BILL_PAYMENT_CACHE:
        bps = _qbo_query(realm_id, access_token,
                         f"SELECT * FROM BillPayment WHERE TxnDate >= '{start_date}' "
                         f"AND TxnDate <= '{end_date}' ORDER BY TxnDate")
        # A payment can settle a Bill dated before the window: fetch every Bill.
        bills = (_qbo_query(realm_id, access_token, "SELECT * FROM Bill ORDER BY TxnDate")
                 if bps else [])
        records, unresolved = bill_payments_as_purchases(bps, bills)
        if unresolved:
            msg = (f"{len(unresolved)} QBO bill payment(s) could not be tied to a bill: "
                   + "; ".join(unresolved[:5]))
            print(f"  (!) {msg}")
            if health is not None:
                health.degraded(msg)
        purchases = _fetch_purchases(realm_id, access_token, start_date, end_date)
        records, dropped = drop_bank_recorded(records, purchases)
        if dropped:
            print(f"  {len(dropped)} QBO bill payment(s) already recorded by the bank feed, "
                  f"counted once: {'; '.join(dropped[:5])}")
        _BILL_PAYMENT_CACHE[key] = records
    return _fetch_purchases(realm_id, access_token, start_date, end_date) + _BILL_PAYMENT_CACHE[key]


def _vendor_matches(vendor_name, keywords):
    name_lower = (vendor_name or "").lower()
    return any(kw in name_lower for kw in keywords)

# ---------------------------------------------------------------------------
# Step 1: Preventive Maintenance -- Heliodyne payments by LLC class
# ---------------------------------------------------------------------------

# Prompt text is tracked config (config/prompts/om_qbo_class_*.md). The
# parent company and the known entities are variables filled from tenant
# config and site_registry, so the tracked prompt names no tenant.
_CLASS_SYSTEM = render_prompt("om_qbo_class_system")


def _ensure_alias_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS qbo_class_aliases (
            alias_id      SERIAL PRIMARY KEY,
            qbo_class     TEXT NOT NULL UNIQUE,
            project_co    TEXT NOT NULL,
            action        TEXT NOT NULL,
            confidence    DOUBLE PRECISION,
            reason        TEXT,
            created_at    TIMESTAMPTZ DEFAULT now()
        )
    """)
    conn.commit()


ALLOCATE_SENTINEL = "__ALLOCATE__"


def _learned_aliases(conn):
    """QBO Class -> project_co for classes resolved to a real entity."""
    try:
        _ensure_alias_table(conn)
        return {r["qbo_class"].strip().lower(): r["project_co"]
                for r in conn.execute(
                    "SELECT qbo_class, project_co FROM qbo_class_aliases "
                    "WHERE project_co <> ?", (ALLOCATE_SENTINEL,))}
    except Exception as exc:
        print(f"  (!) Could not read learned class aliases: {exc}")
        return {}


def _learned_allocations(conn):
    """Classes previously judged portfolio-level — never re-ask Gemini about them."""
    try:
        _ensure_alias_table(conn)
        return {r["qbo_class"] for r in conn.execute(
            "SELECT qbo_class FROM qbo_class_aliases WHERE project_co = ?",
            (ALLOCATE_SENTINEL,))}
    except Exception:
        return set()


def _persist_alias(conn, qbo_class, project_co, action, confidence, reason):
    """Record the decision so the next run is deterministic.

    Preferred home is entities.json (human-editable, shared with the invoice
    scanner). config/ is mounted read-only in containers, so fall back to the DB
    table there and report what should be added by hand.
    """
    wrote_config = False
    if project_co == ALLOCATE_SENTINEL:
        pass                     # portfolio-level: nothing to alias in entities.json
    else:
      try:
        from core.config_loader import config_path
        ents_path = config_path("entities.json")
        data = json.loads(ents_path.read_text())
        ents = data if isinstance(data, list) else data.get("entities", [])
        for e in ents:
            if e.get("legal_name") == project_co:
                aliases = e.setdefault("invoice_name_aliases", [])
                if qbo_class not in aliases:
                    aliases.append(qbo_class)
                ents_path.write_text(json.dumps(data, indent=2) + "\n")
                wrote_config = True
                break
      except OSError:
        pass          # read-only mount — expected inside the container
      except Exception as exc:
        print(f"  (!) entities.json alias write skipped: {exc}")

    try:
        _ensure_alias_table(conn)
        conn.execute(
            "INSERT INTO qbo_class_aliases (qbo_class, project_co, action, confidence, reason) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (qbo_class) DO UPDATE SET "
            "project_co=EXCLUDED.project_co, action=EXCLUDED.action, "
            "confidence=EXCLUDED.confidence, reason=EXCLUDED.reason",
            (qbo_class, project_co, action, confidence, reason),
        )
        conn.commit()
    except Exception as exc:
        print(f"  (!) Could not persist class alias: {exc}")
    return wrote_config


def classify_unknown_class(class_name, conn, context=""):
    """Ask Gemini what an unrecognized QBO Class is.

    Returns (action, project_co, short_name, confidence, reason) where action is
    'match', 'create', 'allocate' or 'unavailable'.

    'unavailable' means Gemini could not be asked (outage, empty answer). It is
    NOT a verdict: the caller allocates for this run only and persists nothing,
    so the class is asked about again next run. Storing it as 'allocate' made a
    one-hour outage a permanent classification (the class is then never re-asked).
    """
    known = [r["project_co"] for r in conn.execute(
        "SELECT DISTINCT project_co FROM site_registry ORDER BY project_co")]
    company = ""
    try:
        company = (get_config("tenant") or {}).get("company_name", "")
    except Exception:
        pass

    listing = "\n".join(f"  - {k}" for k in known)
    user = render_prompt("om_qbo_class_user", class_name=class_name, context=context,
                         company=company or "(unknown)", listing=listing)

    try:
        from core.gemini_helper import call_gemini_json
        result = call_gemini_json(_CLASS_SYSTEM, user, retries=1) or {}
    except Exception as exc:
        print(f"  (!) Gemini class analysis failed for {class_name!r}: {exc}")
        return "unavailable", None, None, 0.0, "gemini unavailable"
    if not result:
        return "unavailable", None, None, 0.0, "gemini returned no answer"

    action     = str(result.get("action") or "allocate").strip().lower()
    project_co = (result.get("project_co") or "").strip()
    short_name = (result.get("short_name") or "").strip()
    confidence = float(result.get("confidence") or 0.0)
    reason     = str(result.get("reason") or "")[:300]

    if action == "match":
        if project_co not in known:                 # never trust an invented name
            lowered = {k.lower(): k for k in known}
            project_co = lowered.get(project_co.lower(), "")
        if not project_co:
            return "allocate", None, None, confidence, f"match target not recognized: {reason}"
    elif action == "create":
        if not project_co:
            return "allocate", None, None, confidence, "create requested without a name"
        if project_co in known:                      # already exists — treat as a match
            action = "match"
    elif action != "allocate":
        return "allocate", None, None, confidence, f"unknown action {action!r}"

    return action, project_co or None, short_name or None, confidence, reason


def _create_project(conn, project_co, short_name, reason, dry_run):
    """Insert a new project_co. kW/PPA are left NULL on purpose: unknown capacity
    must not participate in kW-share allocations until a human fills it in."""
    if dry_run:
        print(f"  [DRY] would create project_co {project_co!r}")
        return
    conn.execute(
        "INSERT INTO site_registry (project_co, short_name, sun_hours_source) "
        "VALUES (?, ?, ?) ON CONFLICT (project_co) DO NOTHING",
        (project_co, short_name or project_co[:20], "unset_new_class"),
    )
    conn.commit()


def _canonical_project_map():
    """Alias (lowercase) -> canonical project_co, longest alias first.

    QBO Class names drift from the legal entity names ("Mapelwood",
    "Bayport Hbr Solar LLC", "Lakeside CC Solar"). Mapping at ingest is the only place
    that holds: normalizing the table afterwards is undone by the next sync.
    """
    ents = get_config("entities")
    ents = ents if isinstance(ents, list) else ents.get("entities", [])
    pairs = []
    for e in ents:
        legal = e.get("legal_name")
        if not legal:
            continue
        pairs.append((legal, legal))
        for alias in (e.get("invoice_name_aliases") or []):
            pairs.append((alias, legal))
        if e.get("short_name"):
            pairs.append((e["short_name"], legal))
    pairs.sort(key=lambda kv: -len(kv[0]))
    return [(a.strip().lower(), c) for a, c in pairs if a and a.strip()]


def canonical_project(name: str, alias_pairs=None):
    """Canonical project_co for a QBO Class name, or None when it is not an SPV
    (the parent company, blanks, or __unclassified__ — all of which get allocated)."""
    if not name or name == "__unclassified__":
        return None
    raw = str(name).strip().lower()
    for alias, canon in (alias_pairs if alias_pairs is not None else _canonical_project_map()):
        if alias == raw:
            return canon
    for alias, canon in (alias_pairs if alias_pairs is not None else _canonical_project_map()):
        if alias in raw or raw in alias:
            return canon
    return None


def _ap_allocator(conn, config=None):
    """(ApAllocator | None, note). Billed-to names resolve like QBO Classes:
    entity aliases, site_registry names, learned aliases. A QBO payee matches
    an AP vendor by name, or through ``paths.qbo_pdf_vendor_aliases`` (the
    bank feed may name the account a vendor is paid into, not the vendor)."""
    from core.om_ap_allocation import build_allocator
    from core.om_qbo_payees import pdf_vendor_aliases, same_pdf_vendor

    aliases = pdf_vendor_aliases(config)

    def same_vendor(payee, ap_vendor):
        return same_pdf_vendor(ap_vendor, payee, aliases)
    pairs = _canonical_project_map()
    pairs += [(r["project_co"].strip().lower(), r["project_co"]) for r in conn.execute(
        "SELECT DISTINCT project_co FROM site_registry")]
    pairs += list(_learned_aliases(conn).items())
    pairs = [(a, c) for a, c in pairs if c and c != ALLOCATE_SENTINEL]
    pairs.sort(key=lambda kv: -len(kv[0]))
    return build_allocator(lambda name: canonical_project(name, pairs), same_vendor)


#: Portfolio-wide costs (insurance, unclassed PM, accounting) are shared by
#: the project companies only. An entity of any other type is not a project
#: company, and used to take a kW share of every spread.
PROJECT_COMPANY_SQL = "COALESCE(entity_type, 'spv') = 'spv'"


def _kw_shares(conn):
    """project_co -> share of total system kWDC across the project companies
    (excludes zero-kW rows)."""
    kw = {}
    for row in conn.execute(
        "SELECT project_co, system_kw_dc FROM site_registry "
        f"WHERE system_kw_dc IS NOT NULL AND system_kw_dc > 0 AND {PROJECT_COMPANY_SQL}"
    ):
        kw[row["project_co"]] = float(row["system_kw_dc"])
    total = sum(kw.values())
    return {k: v / total for k, v in kw.items()} if total > 0 else {}


def _allocate_by_kw(total, shares, base_record):
    """Split `total` across LLCs by kW share, preserving qbo_txn_id.

    Keeping the txn id on every allocated row is what makes re-runs idempotent —
    upsert_records dedupes on (qbo:<id>, project_co).
    """
    out = []
    items = sorted(shares.items())
    running = 0.0
    for i, (project_co, share) in enumerate(items):
        # last LLC absorbs the rounding remainder
        amt = round(total - running, 2) if i == len(items) - 1 else round(total * share, 2)
        running += amt
        rec = dict(base_record)
        rec.update({"project": project_co, "amount": amt,
                    "_share_pct": round(share * 100, 1)})
        out.append(rec)
    return out


def _extract_class_name(line):
    """Return the QBO Class name from a Purchase line item, or None."""
    account_based = line.get("AccountBasedExpenseLineDetail", {})
    class_ref = account_based.get("ClassRef", {})
    if class_ref.get("name"):
        return class_ref["name"]
    # Also check item-based
    item_based = line.get("ItemBasedExpenseLineDetail", {})
    class_ref2 = item_based.get("ClassRef", {})
    return class_ref2.get("name")

def fetch_preventive_maintenance(realm_id, access_token, start_date, end_date, conn, dry_run,
                                 health=None, ap_alloc=None):
    """
    Payments to the configured preventive-maintenance vendors, split by Class (LLC).
    Returns list of dicts: {project, vendor, txn_date, amount, cost_type, qbo_txn_id}
    """
    pm_keywords = _vendor_keywords("Preventative Maintenance")
    print(f"\n  Querying QBO for preventive-maintenance vendor payments ({start_date} to {end_date})...")
    purchases = _fetch_payments(realm_id, access_token, start_date, end_date, health)
    print(f"  Total payment records returned (Purchase + BillPayment): {len(purchases)}")

    def pick(p, line):
        return COST_TYPE_PM if _vendor_matches(_payee(p), pm_keywords) else None

    records = _split_by_class(purchases, pick, conn, dry_run, health, ap_alloc=ap_alloc)
    pm_count = len(records)
    unclassified   = sum(1 for r in records if r["project"] == "__unclassified__")
    print(f"  Preventive-maintenance vendor transactions found: {pm_count} line-splits across LLCs")
    if unclassified:
        print(f"  (!) {unclassified} line(s) have no QBO Class -- will be stored as '__unclassified__'")
        print("      Tip: tag preventive-maintenance payments with a Class in QBO to auto-split by LLC")
    return records


def _vendor_llc_map(config=None):
    """``paths.qbo_vendor_llc``: vendor -> the LLC its UNCLASSED payments belong to.

    A single-site contractor's payment with no QBO Class used to be spread
    across every SPV by kW (a one-site panel wash appeared on every LLC). A
    Class on the line still wins; this only replaces the kW allocation.
    """
    try:
        config = config if config is not None else load_config()
    except Exception:  # noqa: BLE001 - no config means no overrides
        return {}
    return {str(k): str(v) for k, v in
            ((config.get("paths") or {}).get("qbo_vendor_llc") or {}).items()
            if not str(k).startswith("_") and v}


def _vendor_llc(vendor_name, mapping, known_projects):
    """The mapped LLC for *vendor_name*, or None. A mapping to an LLC the
    platform does not know is ignored rather than inventing a project."""
    from core.om_qbo_payees import same_vendor
    for vendor, llc in mapping.items():
        if same_vendor(vendor_name, vendor) and llc in known_projects:
            return llc
    return None


def _split_by_class(purchases, pick, conn, dry_run, health=None, vendor_llc=None,
                    ap_alloc=None):
    """Turn payments into per-LLC cost records by each line's QBO Class.

    ``pick(payment, line)`` names the cost type a line is booked as, or None to
    leave it out; it is called with ``line=None`` for a payment that carries no
    line detail (its whole total is then one unclassified amount). An
    unrecognised Class goes to Gemini once (classify_unknown_class); a
    parent-company or unclassified amount goes to the projects of the AP
    invoices it exactly pays (``ap_alloc``, core/om_ap_allocation.py), and
    only failing that is allocated across SPVs by kW.
    """
    alias_pairs = _canonical_project_map()
    # Names already in the DB and decisions learned on earlier runs both count as
    # known, so a class is only sent to Gemini once in its lifetime.
    alias_pairs += [(r["project_co"].strip().lower(), r["project_co"]) for r in conn.execute(
        "SELECT DISTINCT project_co FROM site_registry")]
    alias_pairs += list(_learned_aliases(conn).items())
    alias_pairs.sort(key=lambda kv: -len(kv[0]))
    shares      = _kw_shares(conn)
    vendor_llc  = _vendor_llc_map() if vendor_llc is None else vendor_llc
    known_projects = {proj for _alias, proj in alias_pairs if proj and proj != ALLOCATE_SENTINEL}
    unknown_mapped = sorted(llc for llc in vendor_llc.values() if llc not in known_projects)
    if unknown_mapped:
        print(f"  (!) paths.qbo_vendor_llc names unknown LLC(s), ignored: {unknown_mapped}")
    allocated   = 0
    pinned      = 0
    by_invoice  = 0
    class_decisions = {c: None for c in _learned_allocations(conn)}  # None = allocate
    new_projects    = []     # action items for the weekly report
    unavailable     = []     # classes allocated provisionally (Gemini unreachable)

    def _remember(class_name, project_co, action, conf, why):
        # A dry run must not write the alias table (or entities.json).
        if not dry_run:
            _persist_alias(conn, class_name, project_co, action, conf, why)

    records = []
    for p in purchases:
        vendor_name = _payee(p)
        txn_id   = p.get("Id", "")
        txn_date = p.get("TxnDate", "")
        total    = float(p.get("TotalAmt", 0))

        # Split amount across lines by (cost type, class)
        lines = p.get("Line", [])
        class_amounts = {}
        has_detail = False
        for line in lines:
            if line.get("DetailType") not in ("AccountBasedExpenseLineDetail", "ItemBasedExpenseLineDetail"):
                continue
            has_detail = True
            cost_type = pick(p, line)
            if not cost_type:
                continue
            class_name = _extract_class_name(line) or "__unclassified__"
            amt = float(line.get("Amount", 0))
            # Credits (negative lines) are RECORDED so the cost nets correctly;
            # only an exact zero carries nothing.
            if amt == 0:
                continue
            key = (cost_type, class_name)
            class_amounts[key] = class_amounts.get(key, 0) + amt

        if not has_detail:
            # No line detail -- assign whole amount as unclassified
            cost_type = pick(p, None)
            if cost_type:
                class_amounts[(cost_type, "__unclassified__")] = total

        for (cost_type, class_name), amt in class_amounts.items():
            if round(amt, 2) == 0:
                continue          # a charge and its credit cancelled exactly
            base = {
                "vendor":     vendor_name,
                "txn_date":   txn_date,
                "amount":     round(amt, 2),
                "cost_type":  cost_type,
                "qbo_txn_id": txn_id,
            }
            if class_name == "__unclassified__":
                canon = None
                class_decisions.setdefault(class_name, None)
            else:
                canon = canonical_project(class_name, alias_pairs)

            # Unrecognized class → let Gemini decide once, then remember it.
            if not canon and class_name not in class_decisions:
                ctx = (f"Vendor: {vendor_name}\nTransaction date: {txn_date}\n"
                       f"Amount on this line: ${amt:,.2f}")
                action, proj, short, conf, why = classify_unknown_class(
                    class_name, conn, context=ctx)
                print(f"  [class] {class_name!r} → {action.upper()}"
                      f"{' ' + repr(proj) if proj else ''} ({conf:.2f}) {why}")
                if action == "create":
                    _create_project(conn, proj, short, why, dry_run)
                    _remember(class_name, proj, action, conf, why)
                    new_projects.append((class_name, proj, conf, why))
                    class_decisions[class_name] = proj
                elif action == "match":
                    _remember(class_name, proj, action, conf, why)
                    class_decisions[class_name] = proj
                elif action == "unavailable":
                    # Allocate for THIS run only; persist nothing so the class
                    # is classified properly once Gemini is back.
                    class_decisions[class_name] = None
                    unavailable.append(class_name)
                else:
                    _remember(class_name, ALLOCATE_SENTINEL, "allocate", conf, why)
                    class_decisions[class_name] = None      # allocate
            if not canon:
                canon = class_decisions.get(class_name)
            if not canon:
                canon = _vendor_llc(vendor_name, vendor_llc, known_projects)
                pinned += 1 if canon else 0

            split = None if canon or not ap_alloc else ap_alloc.allocate(
                vendor_name, round(amt, 2), txn_date)
            if canon:
                records.append({**base, "project": canon})
            elif split:
                by_invoice += 1
                records.extend({**base, "project": proj, "amount": a, "_ap_ids": ids}
                               for proj, a, ids in split)
            elif shares:
                # Parent-company or portfolio-wide booking — allocate across the
                # SPVs by kW, the same rule insurance costs already use.
                allocated += 1
                records.extend(_allocate_by_kw(round(amt, 2), shares, base))
            else:
                records.append({**base, "project": class_name})

    if unavailable:
        msg = (f"{len(unavailable)} QBO Class(es) could not be classified (Gemini "
               f"unavailable) and were allocated across SPVs by kW for this run only: "
               f"{', '.join(repr(c) for c in unavailable)}")
        print(f"  (!) {msg}")
        if health is not None:
            health.degraded(msg)
    if pinned:
        print(f"  {pinned} unclassed line(s) booked to their vendor's LLC (paths.qbo_vendor_llc)")
    if by_invoice:
        print(f"  {by_invoice} unclassed line(s) allocated by the projects on the AP invoices they paid")
    if allocated:
        print(f"  {allocated} parent/unclassified line(s) allocated across "
              f"{len(shares)} LLCs by kWDC")
    if new_projects:
        print(f"\n  (!) ACTION REQUIRED — {len(new_projects)} new project(s) created "
              f"from unrecognized QBO Class names:")
        for cls, proj, conf, why in new_projects:
            print(f"        {cls!r} → {proj!r} (confidence {conf:.2f}) — {why}")
        print("        system_kw_dc and ppa_rate_per_kwh are unset: fill them in")
        print("        site_registry or these projects stay out of kW allocations.")
    return records

# ---------------------------------------------------------------------------
# Step 2: Insurance costs -- allocated by kWDC
# ---------------------------------------------------------------------------

def fetch_insurance_costs(realm_id, access_token, start_date, end_date, conn, dry_run,
                          ap_alloc=None):
    """
    Query Purchase transactions for the insurance vendors.
    A payment that exactly pays some of the insurer's AP invoices goes to the
    projects those invoices are billed to (a broker bills each LLC its own
    premium); any other payment is allocated by system kWDC, as before.
    Returns list of dicts: {project, vendor, txn_date, amount, cost_type, qbo_txn_id}
    """
    insurance_keywords = _vendor_keywords("Insurance")
    print(f"\n  Querying QBO for insurance payments ({start_date} to {end_date})...")
    purchases = _fetch_payments(realm_id, access_token, start_date, end_date)

    # Load kWDC per project company from site_registry
    llc_kw = {}
    for row in conn.execute(
            "SELECT project_co, system_kw_dc FROM site_registry "
            f"WHERE system_kw_dc IS NOT NULL AND system_kw_dc > 0 AND {PROJECT_COMPANY_SQL}"):
        llc_kw[row["project_co"]] = float(row["system_kw_dc"])
    total_kw = sum(llc_kw.values())

    if total_kw <= 0:
        print("  (!) No kWDC data in site_registry -- cannot allocate insurance costs")
        return []

    # kW share per LLC
    kw_share = {llc: kw / total_kw for llc, kw in llc_kw.items()}

    records = []
    insurance_txns = 0
    by_invoice = 0
    for p in purchases:
        vendor_name = (p.get("EntityRef") or p.get("PayeeRef") or {}).get("name", "")
        if not _vendor_matches(vendor_name, insurance_keywords):
            continue

        txn_id   = p.get("Id", "")
        txn_date = p.get("TxnDate", "")
        total    = float(p.get("TotalAmt", 0))
        if total == 0:
            continue          # a negative total is a credit: recorded, not invented

        insurance_txns += 1
        split = ap_alloc.allocate(vendor_name, total, txn_date) if ap_alloc else None
        if split:
            by_invoice += 1
            for project_co, amt, ids in split:
                records.append({
                    "project":    project_co,
                    "vendor":     vendor_name,
                    "txn_date":   txn_date,
                    "amount":     amt,
                    "cost_type":  COST_TYPE_INSURANCE,
                    "qbo_txn_id": txn_id,
                    "_ap_ids":    ids,
                })
            continue
        # Allocate to each LLC by kW share
        allocated_sum = 0
        llc_list = sorted(kw_share.items())
        for i, (project_co, share) in enumerate(llc_list):
            # Last LLC gets remainder to avoid rounding gaps
            if i == len(llc_list) - 1:
                amt = round(total - allocated_sum, 2)
            else:
                amt = round(total * share, 2)
            allocated_sum += amt
            records.append({
                "project":    project_co,
                "vendor":     vendor_name,
                "txn_date":   txn_date,
                "amount":     amt,
                "cost_type":  COST_TYPE_INSURANCE,
                "qbo_txn_id": txn_id,
                "_share_pct": round(share * 100, 1),
            })

    print(f"  Insurance transactions found: {insurance_txns} ({by_invoice} allocated by their AP "
          f"invoices' projects, the rest across {len(llc_kw)} LLCs by kWDC)")
    if insurance_txns and dry_run:
        print("  kWDC shares used:")
        for llc, kw in sorted(llc_kw.items()):
            print(f"    {llc}: {kw} kW ({kw_share[llc]*100:.1f}%)")
    return records

# ---------------------------------------------------------------------------
# Step 3: Accounting / Admin -- the configured accounting vendor(s), split equally across the project companies
# ---------------------------------------------------------------------------

def fetch_accounting_costs(realm_id, access_token, start_date, end_date, conn, dry_run):
    """
    Query Purchase transactions for the configured accounting vendor(s).
    Split each payment equally across the project companies in site_registry.
    Returns list of dicts: {project, vendor, txn_date, amount, cost_type, qbo_txn_id}
    """
    accounting_keywords = _vendor_keywords("Accounting / Admin")
    print(f"\n  Querying QBO for accounting / admin payments ({start_date} to {end_date})...")
    purchases = _fetch_payments(realm_id, access_token, start_date, end_date)

    # Load the project companies from site_registry
    llcs = [row["project_co"] for row in conn.execute(
        f"SELECT DISTINCT project_co FROM site_registry WHERE {PROJECT_COMPANY_SQL} "
        "ORDER BY project_co"
    )]
    if not llcs:
        print("  (!) No LLCs found in site_registry -- cannot split accounting costs")
        return []

    n_llcs = len(llcs)
    records = []
    acct_txns = 0

    for p in purchases:
        vendor_name = (p.get("EntityRef") or p.get("PayeeRef") or {}).get("name", "")
        if not _vendor_matches(vendor_name, accounting_keywords):
            continue

        txn_id   = p.get("Id", "")
        txn_date = p.get("TxnDate", "")
        total    = float(p.get("TotalAmt", 0))
        if total == 0:
            continue          # a negative total is a credit: recorded, not invented

        acct_txns += 1
        # Equal split -- last LLC gets remainder to absorb rounding
        per_llc = round(total / n_llcs, 2)
        allocated_sum = 0
        for i, project_co in enumerate(llcs):
            if i == n_llcs - 1:
                amt = round(total - allocated_sum, 2)
            else:
                amt = per_llc
            allocated_sum += amt
            records.append({
                "project":    project_co,
                "vendor":     vendor_name,
                "txn_date":   txn_date,
                "amount":     amt,
                "cost_type":  COST_TYPE_ACCOUNTING,
                "qbo_txn_id": txn_id,
                "_share_pct": round(100 / n_llcs, 1),
            })

    print(f"  Accounting / admin transactions found: {acct_txns} (split equally across {n_llcs} LLCs)")
    return records

# ---------------------------------------------------------------------------
# Step 4: every other O&M payee -- (vendor, account) pairs classified by the LLM
# ---------------------------------------------------------------------------
# The three steps above know only the vendors om-config names for PM,
# insurance and accounting. Every other payee the book holds is screened here,
# one (vendor, expense account) pair at a time, and the verdict is stored in
# qbo_payee_types (core/om_qbo_payees.py). The model screens and names a type;
# amounts, dates and the per-LLC split are the same code path PM uses.

def _cost_types(config):
    return list((config.get("paths") or {}).get("cost_types") or [])


def _ask_payee_types(batch, cost_types):
    from core.gemini_helper import call_gemini_json
    from core.om_qbo_payees import render_pair_listing
    system = render_prompt("om_qbo_payee_system",
                           cost_types="\n".join(f"- {c}" for c in cost_types))
    user = render_prompt("om_qbo_payee_user", listing=render_pair_listing(batch))
    return call_gemini_json(system, user, retries=1, task="default")


def collect_pairs(payments, skip_vendor):
    """(vendor, account) -> stats over every expense line of a payee not skipped."""
    agg = {}
    for p in payments:
        vendor = _payee(p)
        if skip_vendor(vendor):
            continue
        for line in p.get("Line") or []:
            if line.get("DetailType") not in ("AccountBasedExpenseLineDetail",
                                              "ItemBasedExpenseLineDetail"):
                continue
            key = (vendor, _line_account(line))
            st = agg.setdefault(key, {"vendor": key[0], "account": key[1], "lines": 0,
                                      "total": 0.0, "first": "", "last": "", "samples": []})
            d = p.get("TxnDate") or ""
            st["lines"] += 1
            st["total"] = round(st["total"] + float(line.get("Amount") or 0), 2)
            st["first"] = min(st["first"] or d, d)
            st["last"] = max(st["last"], d)
            memo = (line.get("Description") or "").strip()
            if memo and len(st["samples"]) < 2 and memo not in st["samples"]:
                st["samples"].append(memo[:80])
    return agg


def fetch_classified_costs(realm_id, access_token, start_date, end_date, conn, dry_run,
                           config, health=None, ask=None, ap_alloc=None):
    """Payments to every payee the vendor-named steps do not cover, booked by
    the stored (vendor, account) verdicts. New pairs are classified first."""
    from core.om_qbo_payees import (DEFAULT_MIN_CONFIDENCE, classify_pairs,
                                    load_verdicts, resolve, save_verdicts)
    from core.om_vendor_types import cost_type_for_vendor, qbo_covered_vendors

    cost_types = _cost_types(config)
    if not cost_types:
        print("  (!) om-config paths.cost_types is empty -- payee classification skipped")
        return []
    min_conf = float((config.get("paths") or {}).get("qbo_classify_min_confidence",
                                                     DEFAULT_MIN_CONFIDENCE))
    covered = qbo_covered_vendors(config)

    def skip_vendor(vendor):
        return _vendor_matches(vendor, covered)

    print(f"\n  Classifying QBO payees not named in vendor_type_map ({start_date} to {end_date})...")
    payments = _fetch_payments(realm_id, access_token, start_date, end_date, health)
    pairs = collect_pairs(payments, skip_vendor)
    verdicts = load_verdicts(conn)
    new = [st for key, st in sorted(pairs.items()) if key not in verdicts]
    print(f"  {len(pairs)} (vendor, account) pair(s); {len(new)} not yet classified")

    if new:
        ask = ask or (lambda batch: _ask_payee_types(batch, cost_types))
        fresh, unavailable = classify_pairs(new, cost_types, ask, min_confidence=min_conf)
        for v in fresh:
            verdicts[(v["vendor"], v["account"])] = v
        if fresh and not dry_run:
            from core.prompts import render as _render
            phash = _render("om_qbo_payee_system",
                            cost_types="\n".join(f"- {c}" for c in cost_types)).short_hash
            save_verdicts(conn, fresh, prompt_hash=phash)
            conn.commit()
        if unavailable:
            money = sum(abs(p["total"]) for p in unavailable)
            msg = (f"{len(unavailable)} QBO payee pair(s) (${money:,.2f}) could not be "
                   "classified (model unavailable or no usable answer); they are left out "
                   "of this run and asked again next run")
            print(f"  (!) {msg}")
            if health is not None:
                health.degraded(msg)

    def pick(p, line):
        if line is None:
            return None
        vendor = _payee(p)
        if skip_vendor(vendor):
            return None
        return resolve(verdicts.get((vendor, _line_account(line))),
                       cost_type_for_vendor(config, vendor))

    records = _split_by_class(payments, pick, conn, dry_run, health,
                              vendor_llc=_vendor_llc_map(config), ap_alloc=ap_alloc)

    review = [st for key, st in pairs.items()
              if (verdicts.get(key) or {}).get("status") == "review"
              and (verdicts.get(key) or {}).get("decided_by") != "human"]
    if review:
        money = sum(abs(st["total"]) for st in review)
        print(f"\n  REVIEW: {len(review)} payee pair(s), ${money:,.2f} in all, are below the "
              f"{min_conf:.2f} confidence floor and are NOT counted until decided:")
        for st in sorted(review, key=lambda x: -abs(x["total"]))[:15]:
            v = verdicts[(st["vendor"], st["account"])]
            print(f"    ${st['total']:>11,.2f}  {st['vendor'][:30]:30s}  {st['account'][:36]:36s}"
                  f"  model: {v['cost_type']} ({v['confidence']:.2f})")
        print("    Decide with: fetch-qbo-costs.py --set-payee-type VENDOR ACCOUNT COST_TYPE")
    by_type = {}
    for r in records:
        by_type.setdefault(r["cost_type"], set()).add(r["vendor"])
    for ct, vendors in sorted(by_type.items()):
        print(f"  {ct}: {', '.join(sorted(vendors))}")
    print(f"  Classified-payee cost records: {len(records)}")
    return records


def list_payee_types(conn, status=None):
    rows = conn.execute(
        "SELECT vendor, account, cost_type, confidence, decided_by, status, reason "
        "FROM qbo_payee_types " + ("WHERE status = ? " if status else "")
        + "ORDER BY cost_type, vendor, account", (status,) if status else ()).fetchall()
    for r in rows:
        print(f"  [{r['status']:8s} {r['decided_by']:5s} {r['confidence'] or 0:.2f}] "
              f"{r['cost_type']:26s} {r['vendor'][:30]:30s} {r['account'][:36]:36s} {r['reason'] or ''}")
    print(f"  {len(rows)} pair(s)")

# ---------------------------------------------------------------------------
# Upsert into invoice_history
# ---------------------------------------------------------------------------

def aggregate_records(records):
    """Collapse records onto the unique key (qbo_txn_id, project, cost_type,
    line_key), summing amounts.

    A single QBO purchase can reach one LLC through several Class lines (two
    aliases of the same SPV). Writing them separately would collide on the unique
    key; the row for that key must hold their sum. Order of first appearance is
    kept so output is stable.
    """
    out = {}
    for r in records:
        key = record_key(r)
        if key in out:
            out[key]["amount"] = round(out[key]["amount"] + r["amount"], 2)
        else:
            out[key] = dict(r)
            out[key]["qbo_line_key"] = key[3]
    return list(out.values())


def record_key(r):
    return (str(r.get("qbo_txn_id", "")), r["project"], r["cost_type"],
            r.get("qbo_line_key", ""))


def upsert_records(conn, records, dry_run):
    """Insert/update records into invoice_history, keyed EXACTLY on
    (qbo_txn_id, project_co, cost_type, qbo_line_key).

    The old match was ``notes LIKE '%qbo:<id>%'``: id 12 matched 123 and 1234,
    so rows overwrote each other's amounts and the totals flipped every run.
    A previously voided row that reappears in QBO is reactivated.
    """
    inserted = 0
    updated  = 0
    skipped  = 0

    for r in aggregate_records(records):
        project_co  = r["project"]
        vendor    = r["vendor"]
        txn_date  = r["txn_date"]
        amount    = r["amount"]
        cost_type = r["cost_type"]
        qbo_id    = str(r.get("qbo_txn_id", ""))
        line_key  = r.get("qbo_line_key", "")

        # Derive year from txn_date
        try:
            year = datetime.strptime(txn_date, "%Y-%m-%d").year
        except ValueError:
            year = None

        if dry_run:
            share_str = f" ({r['_share_pct']}%)" if "_share_pct" in r else ""
            print(f"  [DRY] {project_co[:35]:35s} | {vendor[:20]:20s} | {txn_date} | ${amount:>9.2f}{share_str}")
            inserted += 1
            continue

        existing = conn.execute(
            "SELECT invoice_id, amount_usd, status FROM invoice_history "
            "WHERE source='qbo' AND qbo_txn_id=? AND project_co=? "
            "AND cost_type=? AND qbo_line_key=?",
            (qbo_id, project_co, cost_type, line_key)
        ).fetchone()

        if existing:
            if (abs(existing["amount_usd"] - amount) > 0.01
                    or (existing["status"] or "active") != "active"):
                conn.execute(
                    "UPDATE invoice_history SET amount_usd=?, invoice_date=?, status='active' "
                    "WHERE invoice_id=?",
                    (amount, txn_date, existing["invoice_id"])
                )
                updated += 1
            else:
                skipped += 1
        else:
            conn.execute("""
                INSERT INTO invoice_history
                    (project_co, vendor_name, invoice_date, year, amount_usd, cost_type,
                     source, notes, qbo_txn_id, qbo_line_key)
                VALUES (?, ?, ?, ?, ?, ?, 'qbo', ?, ?, ?)
            """, (project_co, vendor, txn_date, year, amount, cost_type,
                  f"QBO txn id qbo:{qbo_id}" + (
                      f" · project from AP invoice(s) #{', #'.join(map(str, r['_ap_ids']))}"
                      if r.get("_ap_ids") else ""),
                  qbo_id, line_key))
            inserted += 1

    return inserted, updated, skipped


# A reconciliation that would void more than this share of the live QBO rows is
# far more likely a broken fetch than a books-wide clean-up: refuse and say so.
MAX_VOID_FRACTION = 0.25
MAX_VOID_FLOOR    = 5


def reconcile_voided(conn, records, start_date, end_date, cost_types, run_date=None):
    """After a SUCCESSFUL FULL fetch, void QBO rows whose key was not seen.

    A voided or reclassified QuickBooks purchase used to leave its old row in
    the ledger for ever. Rows are never deleted (ledger): they get
    status='void' and amount_usd=0, with the old amount kept in notes, so every
    reader that sums amount_usd stays correct without learning about status.

    Returns (voided, refused_reason). Nothing is voided from an empty fetch.
    """
    seen = {record_key(r) for r in aggregate_records(records)}
    if not seen:
        return 0, "fetch returned no records; reconciliation skipped"
    ph = ",".join("?" for _ in cost_types)
    rows = conn.execute(
        "SELECT invoice_id, qbo_txn_id, project_co, cost_type, qbo_line_key, amount_usd, notes "
        "FROM invoice_history "
        "WHERE source='qbo' AND status='active' AND qbo_txn_id IS NOT NULL "
        f"AND invoice_date >= ? AND invoice_date <= ? AND cost_type IN ({ph})",
        (start_date, end_date, *cost_types),
    ).fetchall()
    stale = [r for r in rows
             if (r["qbo_txn_id"], r["project_co"], r["cost_type"], r["qbo_line_key"]) not in seen]
    if not stale:
        return 0, None
    if len(stale) > max(MAX_VOID_FLOOR, MAX_VOID_FRACTION * len(rows)):
        return 0, (f"refusing to void {len(stale)} of {len(rows)} QBO rows in one run "
                   f"(over {int(MAX_VOID_FRACTION*100)}%) — check the QBO fetch before trusting this")
    when = (run_date or date.today()).isoformat()
    for r in stale:
        note = f"{r['notes'] or ''} | VOID {when}: no longer in QBO (was ${r['amount_usd']:,.2f})"
        conn.execute(
            "UPDATE invoice_history SET status='void', amount_usd=0, notes=? WHERE invoice_id=?",
            (note, r["invoice_id"]),
        )
    return len(stale), None

# ---------------------------------------------------------------------------
# List-vendors debug helper
# ---------------------------------------------------------------------------

def list_vendors(realm_id, access_token):
    print("\n  All QBO vendors:")
    vendors = _qbo_query(realm_id, access_token, "SELECT * FROM Vendor")
    for v in sorted(vendors, key=lambda x: x.get("DisplayName", "")):
        print(f"  {v.get('Id'):>5}  {v.get('DisplayName','')}")

# ---------------------------------------------------------------------------
# Census: how is this book actually recorded? (read-only)
# ---------------------------------------------------------------------------
# The cost fetch reads Purchase (Expense / Check / Card) only. A vendor paid as
# Bill + BillPayment is invisible to it. Before teaching it Bills (cost date =
# the BillPayment's date, split by the paid Bill's lines) the census measures
# what is there: transaction types per year, the (vendor, expense account)
# pairs a classifier would see, and for each mapped cost type where its
# vendors' money actually moves. It writes nothing to the database.

CENSUS_ENTITIES = ("Purchase", "Bill", "BillPayment", "VendorCredit", "JournalEntry")
CENSUS_DEFAULT_SINCE = "2023-01-01"


def _payee(txn):
    return ((txn.get("VendorRef") or txn.get("EntityRef") or txn.get("PayeeRef") or {})
            .get("name") or "(no payee)")


def _line_account(line):
    for key in ("AccountBasedExpenseLineDetail", "ItemBasedExpenseLineDetail"):
        detail = line.get(key) or {}
        ref = detail.get("AccountRef") or detail.get("ItemRef") or {}
        if ref.get("name"):
            return ref["name"]
    return "(no account)"


def census_summary(entities: dict, type_keywords: dict, top: int = 25) -> dict:
    """Pure aggregation over raw QBO entities (no I/O), so it is testable.

    ``entities`` maps a QBO entity name to its list of raw rows;
    ``type_keywords`` maps a cost type to its vendor fragments.
    """
    by_year = {}
    for etype, rows in entities.items():
        counts = {}
        for r in rows:
            year = (r.get("TxnDate") or "")[:4] or "????"
            counts[year] = counts.get(year, 0) + 1
        by_year[etype] = dict(sorted(counts.items()))

    pairs = {}
    for etype in ("Purchase", "Bill"):
        agg = {}
        for txn in entities.get(etype, []):
            vendor = _payee(txn)
            for line in txn.get("Line") or []:
                if "Amount" not in line or line.get("DetailType") not in (
                        "AccountBasedExpenseLineDetail", "ItemBasedExpenseLineDetail"):
                    continue
                key = (vendor, _line_account(line))
                n, total, last = agg.get(key, (0, 0.0, ""))
                agg[key] = (n + 1, total + float(line["Amount"]),
                            max(last, txn.get("TxnDate") or ""))
        pairs[etype] = sorted(
            ({"vendor": v, "account": a, "lines": n, "total": round(t, 2), "last": last}
             for (v, a), (n, t, last) in agg.items()),
            key=lambda p: -p["total"])[:top]

    # Where does each mapped cost type's money move? Purchase and BillPayment
    # are payment-dated (the cost date this platform uses); Bill is shown so a
    # bill with no payment yet is visible too.
    by_type = {}
    for cost_type, keywords in type_keywords.items():
        row = {}
        for etype in ("Purchase", "Bill", "BillPayment"):
            hits = [t for t in entities.get(etype, [])
                    if _vendor_matches(_payee(t), keywords)]
            dates = sorted(t.get("TxnDate") or "" for t in hits)
            row[etype] = {"count": len(hits),
                          "total": round(sum(float(t.get("TotalAmt") or 0) for t in hits), 2),
                          "newest": dates[-1] if dates else None}
        by_type[cost_type] = row

    return {"by_year": by_year, "pairs": pairs, "by_cost_type": by_type}


def run_census(realm_id, access_token, since, config, top=25):
    """Fetch the census entities from QBO and print the summary. Read-only."""
    from core.om_vendor_types import vendor_keywords
    entities = {}
    for etype in CENSUS_ENTITIES:
        sql = f"SELECT * FROM {etype} WHERE TxnDate >= '{since}' ORDER BY TxnDate"
        entities[etype] = _qbo_query(realm_id, access_token, sql)
    type_keywords = {ct: vendor_keywords(config, ct)
                     for ct in (COST_TYPE_PM, COST_TYPE_INSURANCE, COST_TYPE_ACCOUNTING)}
    s = census_summary(entities, type_keywords, top=top)

    print(f"\n  QBO CENSUS since {since} (read-only — nothing is written)")
    print("\n  Transactions per type per year:")
    for etype, counts in s["by_year"].items():
        cells = "  ".join(f"{y}:{n}" for y, n in counts.items()) or "none"
        print(f"    {etype:13s} total {sum(counts.values()):5d}   {cells}")
    print("\n  Mapped cost types — where their vendors' money moves:")
    for cost_type, row in s["by_cost_type"].items():
        kws = ", ".join(type_keywords[cost_type]) or "(no vendors mapped)"
        print(f"    {cost_type}  [{kws}]")
        for etype, v in row.items():
            print(f"      {etype:12s} {v['count']:5d} txns  ${v['total']:>12,.2f}  newest {v['newest']}")
    for etype, rows in s["pairs"].items():
        print(f"\n  Top {top} (vendor, expense account) pairs in {etype} lines, by amount:")
        for p in rows:
            print(f"    ${p['total']:>12,.2f}  {p['lines']:4d} lines  last {p['last']}  "
                  f"{p['vendor'][:32]:32s}  {p['account'][:40]}")
    return s

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Fetch PM, Insurance, and Accounting costs from QBO into O&M DB")
    parser.add_argument("--start", default=DEFAULT_START, metavar="YYYY-MM-DD",
                        help="Start date for QBO query (default: 2021-01-01)")
    parser.add_argument("--end", default=date.today().strftime("%Y-%m-%d"), metavar="YYYY-MM-DD",
                        help="End date for QBO query (default: today)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print records without writing to DB")
    parser.add_argument("--list-vendors", action="store_true",
                        help="List all QBO vendors and exit (for debugging)")
    parser.add_argument("--census", action="store_true",
                        help="Read-only: count QBO transaction types and summarise vendor/account "
                             "pairs, then exit. Writes nothing to the database.")
    parser.add_argument("--census-since", default=CENSUS_DEFAULT_SINCE, metavar="YYYY-MM-DD",
                        help=f"Census window start (default: {CENSUS_DEFAULT_SINCE})")
    parser.add_argument("--pm-only", action="store_true", help="Fetch Preventive Maintenance only")
    parser.add_argument("--insurance-only", action="store_true", help="Fetch Insurance only")
    parser.add_argument("--accounting-only", action="store_true", help="Fetch Accounting / Admin only")
    parser.add_argument("--payee-types", nargs="?", const="all", metavar="STATUS",
                        help="List stored (vendor, account) verdicts (all, or 'review') and exit. "
                             "No QuickBooks call.")
    parser.add_argument("--set-payee-type", nargs=3, metavar=("VENDOR", "ACCOUNT", "COST_TYPE"),
                        help="Record a person's verdict for one pair (a cost type, or not_om) "
                             "and exit. It outranks every model verdict. No QuickBooks call.")
    args = parser.parse_args()

    config = load_config()
    conn   = open_db()
    health = RunHealth("qbo-costs")

    print("=" * 60)
    print("  QBO Cost Fetcher -- Preventive Maintenance + Insurance + Accounting")
    if args.dry_run:
        print("  DRY-RUN mode -- no DB writes")
    print("=" * 60)

    if args.payee_types or args.set_payee_type:
        if args.set_payee_type:
            from core.om_qbo_payees import set_human_verdict
            vendor, account, cost_type = args.set_payee_type
            set_human_verdict(conn, vendor, account, cost_type, _cost_types(config))
            conn.commit()
            print(f"  Recorded: ({vendor!r}, {account!r}) -> {cost_type} (human)")
        else:
            list_payee_types(conn, None if args.payee_types == "all" else args.payee_types)
        conn.close()
        return 0

    _PURCHASE_CACHE.clear()
    _BILL_PAYMENT_CACHE.clear()
    print("\n  Authenticating with QuickBooks Online...")
    access_token, realm_id = get_access_token(config)
    print(f"  Connected (realm_id={realm_id})")

    if args.census:
        run_census(realm_id, access_token, args.census_since, config)
        conn.close()
        return 0

    if args.list_vendors:
        list_vendors(realm_id, access_token)
        conn.close()
        return

    all_records = []
    only_filter = args.pm_only or args.insurance_only or args.accounting_only

    # A payment with no project Class (and every insurer payment) is allocated
    # to the projects of the AP invoices it exactly pays, when there are any.
    ap_alloc, ap_note = _ap_allocator(conn, config)
    print(f"  {ap_note}")

    if not only_filter or args.pm_only:
        pm_records = fetch_preventive_maintenance(
            realm_id, access_token, args.start, args.end, conn, args.dry_run, health=health,
            ap_alloc=ap_alloc,
        )
        all_records.extend(pm_records)

    if not only_filter or args.insurance_only:
        ins_records = fetch_insurance_costs(
            realm_id, access_token, args.start, args.end, conn, args.dry_run, ap_alloc=ap_alloc
        )
        all_records.extend(ins_records)

    if not only_filter or args.accounting_only:
        acct_records = fetch_accounting_costs(
            realm_id, access_token, args.start, args.end, conn, args.dry_run
        )
        all_records.extend(acct_records)

    if not only_filter:
        all_records.extend(fetch_classified_costs(
            realm_id, access_token, args.start, args.end, conn, args.dry_run, config,
            health=health, ap_alloc=ap_alloc))
    if ap_alloc and ap_alloc.matched:
        print(f"\n  {len(ap_alloc.matched)} payment(s) allocated by AP invoice project:")
        for vendor, day, total, ids in ap_alloc.matched:
            print(f"    {day} {vendor[:30]:30s} ${total:>10,.2f}  AP #{', #'.join(map(str, ids))}")

    print(f"\n  Total records to upsert: {len(all_records)}")

    # "The fetch returned" is not "costs arrived". From 2025-02 to 2026-11 this
    # step found nothing new every week and exited 0, so the weekly report was
    # green while the P&L carried no PM / insurance / accounting cost at all.
    # A cost type the tenant maps vendors to, whose newest QBO payment is older
    # than the allowed gap (or absent), is a DEGRADED input.
    fetched_types = [ct for ct, wanted in (
        (COST_TYPE_PM, not only_filter or args.pm_only),
        (COST_TYPE_INSURANCE, not only_filter or args.insurance_only),
        (COST_TYPE_ACCOUNTING, not only_filter or args.accounting_only)) if wanted]
    if args.end >= date.today().strftime("%Y-%m-%d"):
        max_gap = int((config.get("paths") or {}).get("qbo_max_gap_days", QBO_MAX_GAP_DAYS))
        for msg in stale_cost_types(all_records, fetched_types, config, date.today(), max_gap):
            health.degraded(msg)
            print(f"  (!) {msg}")

    if args.dry_run:
        print("\n  --- DRY RUN PREVIEW ---")
        pm_recs   = [r for r in all_records if r["cost_type"] == COST_TYPE_PM]
        ins_recs  = [r for r in all_records if r["cost_type"] == COST_TYPE_INSURANCE]
        acct_recs = [r for r in all_records if r["cost_type"] == COST_TYPE_ACCOUNTING]
        if pm_recs:
            print(f"\n  Preventive Maintenance ({len(pm_recs)} records):")
            upsert_records(conn, pm_recs, dry_run=True)
        if ins_recs:
            print(f"\n  Insurance ({len(ins_recs)} records, showing first 20):")
            upsert_records(conn, ins_recs[:20], dry_run=True)
            if len(ins_recs) > 20:
                print(f"  ... and {len(ins_recs) - 20} more")
        if acct_recs:
            print(f"\n  Accounting / Admin ({len(acct_recs)} records, showing first 20):")
            upsert_records(conn, acct_recs[:20], dry_run=True)
            if len(acct_recs) > 20:
                print(f"  ... and {len(acct_recs) - 20} more")
        named = (COST_TYPE_PM, COST_TYPE_INSURANCE, COST_TYPE_ACCOUNTING)
        other = [r for r in all_records if r["cost_type"] not in named]
        if other:
            print(f"\n  Classified payees ({len(other)} records) -- totals by type and vendor:")
            totals = {}
            for r in other:
                k = (r["cost_type"], r["vendor"])
                totals[k] = round(totals.get(k, 0) + r["amount"], 2)
            for (ct, v), amt in sorted(totals.items()):
                print(f"    {ct:26s} {v[:34]:34s} ${amt:>12,.2f}")
    else:
        ins, upd, skp = upsert_records(conn, all_records, dry_run=False)
        conn.commit()
        save_db(conn)
        print(f"\n  Results: {ins} inserted | {upd} updated | {skp} skipped (unchanged)")

        # Reconcile only after a successful FULL fetch (all three cost types,
        # whole default window): a partial or filtered run cannot say what is gone.
        full = (not only_filter and args.start == DEFAULT_START
                and args.end == date.today().strftime("%Y-%m-%d"))
        if full:
            # Every type a QBO row can carry: a pair later decided not_om
            # disappears from the fetch, and its rows must be voided too.
            all_types = sorted({COST_TYPE_PM, COST_TYPE_INSURANCE, COST_TYPE_ACCOUNTING,
                                *_cost_types(config)})
            voided, refused = reconcile_voided(
                conn, all_records, args.start, args.end, all_types)
            conn.commit()
            if refused:
                health.degraded(f"QBO reconciliation: {refused}")
                print(f"  (!) {refused}")
            else:
                print(f"  Reconciliation: {voided} row(s) no longer in QBO marked void")
            # One source per vendor: a vendor QBO now pays has its scanned
            # PDF invoices superseded (never deleted), or both would count.
            from core.om_qbo_payees import (pdf_vendor_aliases, qbo_sourced_vendors,
                                            supersede_pdf_rows)
            gone = supersede_pdf_rows(conn, qbo_sourced_vendors(conn), date.today().isoformat(),
                                      pdf_vendor_aliases(config))
            conn.commit()
            if gone:
                print(f"  {len(gone)} PDF-scanned row(s) superseded by QBO payments:")
                for g in gone:
                    print(f"    #{g['invoice_id']} {g['vendor']} (${g['amount']:,.2f}) "
                          f"-> QBO vendor {g['qbo_vendor']!r}")
        else:
            print("  Reconciliation skipped (partial window or --*-only run)")

    conn.close()
    print("\nDone.")
    health.print_summary()
    return health.exit_code()

if __name__ == "__main__":
    sys.exit(main() or 0)