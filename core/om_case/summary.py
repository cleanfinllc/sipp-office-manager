"""A deterministic closed-case document, indexed for precedent retrieval.

No LLM: the same ticket must produce the same text on every run, or the vector
store's content hash changes for no reason and precedent retrieval drifts.
This is the document ``rag_documents.doc_type='om_case'`` holds — the thing the
case agent reads when it asks "what happened last time this site/model/vendor
had this fault".
"""
from __future__ import annotations

import structlog

from datetime import datetime

from .case_file import CaseFile

logger = structlog.get_logger(__name__)


def _days_open(case: CaseFile) -> str:
    try:
        start = datetime.fromisoformat(str(case.ticket.get("detected_at"))[:19])
    except (TypeError, ValueError):
        return "unknown"
    raw_end = case.ticket.get("closed_at")
    try:
        end = datetime.fromisoformat(str(raw_end)[:19]) if raw_end else datetime.now()
    except ValueError:
        end = datetime.now()
    return str(max(0, (end - start).days))


def case_summary(case: CaseFile) -> str:
    """Fault, asset, vendor, what was done, cost, days open, how it closed."""
    t = case.ticket
    site = case.asset.get("site") or {}
    inv = case.asset.get("inverter") or {}
    vendor = case.vendor.get("assigned") or {}

    done = [
        f"{r.data.get('action')} ({r.data.get('mode')}) -> "
        f"{r.data.get('gmail_message_id') or r.data.get('gmail_draft_id') or 'no message'}"
        for r in case.dispatch
    ]
    evidence = [
        f"{r.data.get('kind')}: {r.data.get('summary') or r.data.get('subject') or ''}"
        for r in case.evidence
    ]
    amounts = sorted({
        float(r.data["amount_usd"]) for r in case.evidence
        if r.data.get("amount_usd") is not None
    } | {
        float(r["amount_usd"]) for r in (case.costs.get("invoice_history") or [])
        if r.get("amount_usd") is not None
    })

    lines = [
        f"O&M CLOSED CASE incident {case.incident_id} — {case.site_name} / "
        f"{t.get('ae_inverter_name') or 'site-level'}",
        f"origin: {t.get('origin') or 'alsoenergy'} | work_category: "
        f"{t.get('work_category') or 'n/a'} | priority: {t.get('priority') or 'n/a'}",
        f"fault: {t.get('fault_type') or 'unknown'} — "
        f"{t.get('fault_details') or 'no details recorded'}",
        f"asset: {site.get('project_co') or 'unknown LLC'} | "
        f"model {inv.get('model_string') or 'unknown'} | "
        f"rated {inv.get('rated_kw') or '?'} kW",
        f"vendor: {vendor.get('company_name') or 'none assigned'}"
        f" ({vendor.get('specialty') or 'n/a'})",
        f"dispatch: {'; '.join(done) if done else 'no dispatch recorded'}",
        f"evidence: {'; '.join(evidence) if evidence else 'none recorded'}",
        f"amounts: {', '.join(f'${a:,.2f}' for a in amounts) if amounts else 'none'}",
        f"days open: {_days_open(case)}",
        f"closed as: {t.get('status')} at {t.get('closed_at') or 'not stamped'}"
        f" | vendor_confirmed={t.get('vendor_confirmed') or 0}",
    ]
    if t.get("notes"):
        lines.append(f"notes: {str(t['notes'])[-800:]}")
    return "\n".join(lines)


def index_case_summary(store, case: CaseFile, scope_key: str = "*") -> int | None:
    """Index (or refresh) a closed ticket's summary. Idempotent via source_key."""
    return store.upsert(
        "om_case",
        case_summary(case),
        {
            "incident_id": case.incident_id,
            "site": case.site_name,
            "site_id": (case.asset.get("site") or {}).get("site_id"),
            "vendor_id": (case.ticket.get("vendor_id")),
            "inverter_model": (case.asset.get("inverter") or {}).get("model_string"),
            "status": case.status,
            "fault_type": case.ticket.get("fault_type"),
        },
        scope_key=scope_key,
        source_key=f"incident:{case.incident_id}",
    )


def index_closed_case(incident_id: int) -> int | None:
    """Build a ticket's case and index its summary. BEST EFFORT, never raises.

    Called after the console closes a ticket and by ``scripts/rag_index.py``.
    A failure to index must not undo or fail the close, so every error is
    logged and swallowed. Only a CLOSED ticket is indexed: an open one is not
    precedent.
    """
    try:
        from core.om_case.case_file import Connections, build_case_file
        from core.vector_store import get_vector_store
        from db.connection import get_connection

        om = get_connection("om")
        try:
            try:
                ap = get_connection("ap")
            except Exception:  # noqa: BLE001
                ap = None
            try:
                case = build_case_file(incident_id,
                                       conns=Connections(om=om, ap=ap), mail=None,
                                       include_precedent=False)
            finally:
                if ap is not None:
                    ap.close()
        finally:
            om.close()
        if not case.is_closed:
            return None
        store = get_vector_store()
        if not store.is_available():
            return None
        return index_case_summary(store, case)
    except Exception as exc:  # noqa: BLE001
        logger.warning("index_closed_case_failed", incident_id=incident_id,
                       error=f"{type(exc).__name__}: {exc}")
        return None
