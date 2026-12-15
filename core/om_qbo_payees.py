"""Which QuickBooks payments are O&M costs, and of what type — classified per
(vendor, expense account) pair.

The cost fetcher used to know only the vendors named in om-config
``vendor_type_map``. A vendor nobody mapped (a new panel-washing contractor, a
PM vendor hired after the old one stopped) was invisible however much the
books paid it. This module classifies every (payee, expense account) pair the
book holds, once, and records the verdict in ``qbo_payee_types``:

* The LLM SCREENS a pair: is this line an O&M cost of a solar asset, and which
  type? It never does arithmetic — amounts, dates and splits stay in code.
* A HUMAN verdict (``decided_by='human'``) is never overwritten by the model.
* ``vendor_type_map`` still names a vendor's type where a human configured it:
  for a pair the model screens in as O&M, the configured type wins over the
  model's. A configured fragment (part of a vendor's name) is a folder-name hint, so it never
  pulls a pair in that the model screened OUT (a distribution, a lease).
* Below ``min_confidence`` the pair goes to ``review`` and is NOT counted until
  a person decides it (``fetch-qbo-costs.py --set-payee-type``).
* A model outage is ``unavailable``: nothing is stored, the pair is asked again
  next run, and the run is DEGRADED — never a verdict.

Pure functions here take the LLM as an injected callable so they are testable
without a model; the DB helpers take a connection.
"""
from __future__ import annotations

import re
from typing import Callable, Iterable

NOT_OM = "not_om"
DEFAULT_MIN_CONFIDENCE = 0.85
BATCH_SIZE = 40

STATUS_ACCEPTED = "accepted"
STATUS_REVIEW = "review"

# Legal-form and filler tokens that differ between how QBO and a PDF folder
# spell one vendor ("Glint Wash Solar" vs "DG Glint Wash Solar, LLC").
_FILLER = {"inc", "llc", "co", "corp", "corporation", "ltd", "the", "company",
           "dg", "payments", "payment", "pay", "invoice"}


def vendor_tokens(name: str) -> list[str]:
    words = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split()
    return [w for w in words if w not in _FILLER]


def same_vendor(a: str, b: str) -> bool:
    """True when one name's tokens appear, in order and contiguous, in the other's.

    Requires at least two tokens or six characters on the shorter side, so a
    bare "AC" or "BLE" never swallows an unrelated vendor.
    """
    ta, tb = vendor_tokens(a), vendor_tokens(b)
    if not ta or not tb:
        return False
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(short) < 2 and len("".join(short)) < 6:
        return short == long_
    n = len(short)
    if any(long_[i:i + n] == short for i in range(len(long_) - n + 1)):
        return True
    # Punctuation inside a name splits it differently on each side: the PDF
    # folder's "BZ Volt" is QBO's "B-Z Volt  Company" ([bz, volt] vs
    # [b, z, volt]). Compare contiguous runs with the spaces removed.
    joined = "".join(short)
    return any("".join(long_[i:j]) == joined
               for i in range(len(long_)) for j in range(i + 1, len(long_) + 1))


def pdf_vendor_aliases(config: dict | None) -> dict[str, str]:
    """``paths.qbo_pdf_vendor_aliases``: PDF-folder vendor name -> QBO payee name.

    For a folder name too short or too different for :func:`same_vendor` to
    tie to its QuickBooks payee ("HBE" is "Heliodyne Bright Electric Inc.").
    """
    raw = ((config or {}).get("paths") or {}).get("qbo_pdf_vendor_aliases") or {}
    return {k: v for k, v in raw.items() if not k.startswith("_") and isinstance(v, str)}


def same_pdf_vendor(pdf_name: str, qbo_name: str, aliases: dict[str, str] | None = None) -> bool:
    """:func:`same_vendor`, or a configured alias of the PDF name that is."""
    if same_vendor(pdf_name, qbo_name):
        return True
    key = vendor_tokens(pdf_name)
    return any(vendor_tokens(alias) == key and same_vendor(target, qbo_name)
               for alias, target in (aliases or {}).items())


def status_for(cost_type: str, confidence: float, min_confidence: float) -> str:
    return STATUS_ACCEPTED if confidence >= min_confidence else STATUS_REVIEW


def resolve(pair_verdict: dict | None, configured_type: str | None) -> str | None:
    """The cost type a pair's lines are booked as, or None (not counted).

    ``pair_verdict`` is the stored row (or None when never classified);
    ``configured_type`` is the vendor's ``vendor_type_map`` type, if any.
    """
    if not pair_verdict:
        return None
    if pair_verdict.get("decided_by") == "human":
        ct = pair_verdict.get("cost_type")
        return None if ct == NOT_OM else ct
    if pair_verdict.get("status") != STATUS_ACCEPTED:
        return None
    ct = pair_verdict.get("cost_type")
    if ct == NOT_OM:
        return None
    return configured_type or ct


def classify_pairs(pairs: list[dict], cost_types: list[str], ask: Callable[[list[dict]], object],
                   min_confidence: float = DEFAULT_MIN_CONFIDENCE,
                   batch_size: int = BATCH_SIZE) -> tuple[list[dict], list[dict]]:
    """Classify ``pairs`` ({vendor, account, ...stats}) in batches.

    ``ask(batch)`` returns the model's parsed JSON for one batch, or None on an
    outage. Returns (verdicts, unavailable_pairs). A verdict naming a cost type
    outside the taxonomy, or an item the model skipped, is unavailable — never
    guessed.
    """
    allowed = set(cost_types) | {NOT_OM}
    verdicts, unavailable = [], []
    for start in range(0, len(pairs), batch_size):
        batch = pairs[start:start + batch_size]
        try:
            answer = ask(batch)
        except Exception:
            answer = None
        items = _items(answer)
        by_index = {}
        for it in items:
            try:
                by_index[int(it.get("i"))] = it
            except (TypeError, ValueError):
                continue
        for i, pair in enumerate(batch, start=1):
            it = by_index.get(i)
            ct = str((it or {}).get("cost_type") or "").strip()
            if not it or ct not in allowed:
                unavailable.append(pair)
                continue
            try:
                conf = max(0.0, min(1.0, float(it.get("confidence") or 0.0)))
            except (TypeError, ValueError):
                conf = 0.0
            verdicts.append({
                "vendor": pair["vendor"], "account": pair["account"],
                "cost_type": ct, "confidence": conf,
                "reason": str(it.get("reason") or "")[:300],
                "decided_by": "llm",
                "status": status_for(ct, conf, min_confidence),
            })
    return verdicts, unavailable


def _items(answer) -> list[dict]:
    """Accept the envelope the prompt asks for and the bare-list shape models
    also return (see the Asset Terms lesson: an output shape is a convention)."""
    if isinstance(answer, dict):
        answer = answer.get("items") or answer.get("pairs") or answer.get("results") or []
    return [a for a in answer if isinstance(a, dict)] if isinstance(answer, list) else []


def render_pair_listing(pairs: Iterable[dict]) -> str:
    lines = []
    for i, p in enumerate(pairs, start=1):
        memo = "; ".join(p.get("samples") or [])[:160]
        lines.append(
            f"{i}. vendor: {p['vendor']} | account: {p['account']} | "
            f"{p.get('lines', 0)} line(s), ${p.get('total', 0):,.2f}, "
            f"{p.get('first', '')}..{p.get('last', '')}"
            + (f" | memo: {memo}" if memo else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Storage (om_db.qbo_payee_types)
# ---------------------------------------------------------------------------

def load_verdicts(conn) -> dict[tuple[str, str], dict]:
    rows = conn.execute(
        "SELECT vendor, account, cost_type, confidence, reason, decided_by, status "
        "FROM qbo_payee_types").fetchall()
    return {(r["vendor"], r["account"]): dict(r) for r in rows}


def save_verdicts(conn, verdicts: list[dict], prompt_hash: str = "") -> int:
    """Upsert model verdicts. A human verdict is never overwritten."""
    for v in verdicts:
        conn.execute(
            "INSERT INTO qbo_payee_types (vendor, account, cost_type, confidence, reason, "
            "decided_by, status, prompt_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (vendor, account) DO UPDATE SET cost_type=EXCLUDED.cost_type, "
            "confidence=EXCLUDED.confidence, reason=EXCLUDED.reason, status=EXCLUDED.status, "
            "prompt_hash=EXCLUDED.prompt_hash, updated_at=now() "
            "WHERE qbo_payee_types.decided_by <> 'human'",
            (v["vendor"], v["account"], v["cost_type"], v["confidence"], v["reason"],
             v.get("decided_by", "llm"), v["status"], prompt_hash))
    return len(verdicts)


def set_human_verdict(conn, vendor: str, account: str, cost_type: str, cost_types: list[str],
                      reason: str = "") -> None:
    """Record a person's decision for one pair; it outranks every model verdict."""
    if cost_type not in set(cost_types) | {NOT_OM}:
        raise ValueError(f"{cost_type!r} is not a cost type ({', '.join(cost_types)}, {NOT_OM})")
    conn.execute(
        "INSERT INTO qbo_payee_types (vendor, account, cost_type, confidence, reason, "
        "decided_by, status) VALUES (?, ?, ?, 1.0, ?, 'human', 'accepted') "
        "ON CONFLICT (vendor, account) DO UPDATE SET cost_type=EXCLUDED.cost_type, "
        "confidence=1.0, reason=EXCLUDED.reason, decided_by='human', status='accepted', "
        "updated_at=now()",
        (vendor, account, cost_type, reason or "set by a person"))


def qbo_sourced_vendors(conn) -> list[str]:
    """Vendors whose costs currently come from QuickBooks payments.

    Derived from what actually landed (active QBO rows with money), so the PDF
    scanner and the supersede step agree with the ledger, not with a list.
    """
    return [r["vendor_name"] for r in conn.execute(
        "SELECT DISTINCT vendor_name FROM invoice_history "
        "WHERE source='qbo' AND status='active' AND amount_usd <> 0").fetchall()]


def supersede_pdf_rows(conn, qbo_vendors: list[str], run_date: str,
                       aliases: dict[str, str] | None = None) -> list[dict]:
    """Zero the PDF-scanned rows of every vendor QuickBooks now supplies.

    One source per vendor: QuickBooks is the book of record and is dated by
    PAYMENT, so a vendor's scanned invoices and its QBO payments would count the
    same cost twice. Rows are never deleted — status 'superseded', amount 0, old
    amount kept in notes — the same ledger rule as a voided QBO row.
    """
    rows = conn.execute(
        "SELECT invoice_id, vendor_name, amount_usd, notes FROM invoice_history "
        "WHERE source='pdf_scan' AND status='active'").fetchall()
    done = []
    for r in rows:
        match = next((v for v in qbo_vendors
                      if same_pdf_vendor(r["vendor_name"], v, aliases)), None)
        if not match:
            continue
        note = (f"{r['notes'] or ''} | SUPERSEDED {run_date}: {match!r} costs come from "
                f"QBO payments (was ${r['amount_usd']:,.2f})").lstrip(" |")
        conn.execute("UPDATE invoice_history SET status='superseded', amount_usd=0, notes=? "
                     "WHERE invoice_id=?", (note, r["invoice_id"]))
        done.append({"invoice_id": r["invoice_id"], "vendor": r["vendor_name"],
                     "qbo_vendor": match, "amount": r["amount_usd"]})
    return done
