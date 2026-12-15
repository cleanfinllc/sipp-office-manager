#!/usr/bin/env python3
"""
RAG Indexer — populate the rag_documents vector store.

Usage:
    python scripts/rag_index.py --full          # index all incidents + vendors
    python scripts/rag_index.py --incremental    # only rows updated in last 24h

Reads from om_db (incident_tracker) and ap_db (invoices) via Cloud SQL,
generates embeddings with Gemini ``gemini-embedding-001``, and upserts into
office_manager_db.rag_documents.

Every write passes a ``source_key`` (``incident:<id>`` for both ``om_incident`` and ``om_case``,
``vendor:<name>``), so a re-run updates rows instead of appending duplicates:
production held 3,128 ``om_incident`` documents for 335 tickets before this.
"""
from __future__ import annotations

import argparse
import structlog
import sys
import time
from pathlib import Path

logger = structlog.get_logger(__name__)

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

def _get_vector_store():
    from core.vector_store import get_vector_store
    store = get_vector_store()
    if not store.is_available():
        logger.error("pgvector not available — ensure Cloud SQL proxy is running and extension is enabled")
        sys.exit(1)
    return store

def _index_incidents(store, incremental: bool = False) -> int:
    """Index om_db.incident_tracker rows as om_incident documents."""
    from db.connection import get_connection

    conn = get_connection("om")
    try:
        where = "WHERE i.updated_at >= NOW() - INTERVAL '1 day'" if incremental else ""
        cur = conn.execute(f"""
            SELECT i.incident_id, i.ae_site_name, i.ae_inverter_name,
                   i.fault_type, i.fault_details, i.status, i.priority,
                   i.daily_revenue_loss_usd, i.detected_at
              FROM incident_tracker i
              {where}
              ORDER BY i.detected_at DESC
        """)
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    count = 0
    for row in rows:
        content = (
            f"{row['ae_site_name']} {row['ae_inverter_name'] or ''}: "
            f"{row['fault_details'] or row['fault_type'] or 'unknown fault'} "
            f"(priority: {row.get('priority', '?')}, status: {row.get('status', '?')})"
        )
        metadata = {
            "incident_id": row["incident_id"],
            "site": row["ae_site_name"],
            "inverter": row["ae_inverter_name"],
            "status": row.get("status"),
            "priority": row.get("priority"),
        }
        rid = store.upsert("om_incident", content, metadata,
                           source_key=f"incident:{row['incident_id']}")
        if rid is not None:
            count += 1
            if count % 10 == 0:
                logger.info("  indexed %d incidents...", count)
                time.sleep(0.5)  # rate-limit Gemini embedding API

    return count

def _index_cases(store, incremental: bool = False) -> int:
    """Index every CLOSED ticket's deterministic summary as an ``om_case`` document.

    This is what the case agent's precedent section searches; until now nothing
    filled it. ``source_key='incident:<id>'`` makes a re-run update in place.
    """
    from core.om_case.summary import index_closed_case
    from db.connection import get_connection

    conn = get_connection("om")
    try:
        where = "AND updated_at >= NOW() - INTERVAL '1 day'" if incremental else ""
        ids = [r["incident_id"] for r in conn.execute(
            f"SELECT incident_id FROM incident_tracker WHERE status = 'CLOSED' "
            f"{where} ORDER BY incident_id").fetchall()]
    finally:
        conn.close()

    count = 0
    for incident_id in ids:
        if index_closed_case(incident_id) is not None:
            count += 1
            if count % 10 == 0:
                logger.info("  indexed %d closed cases...", count)
                time.sleep(0.5)  # rate-limit Gemini embedding API
    return count


def _index_vendors(store, incremental: bool = False) -> int:
    """Index distinct vendor info from ap_db.invoices as vendor_kb documents."""
    from db.connection import get_connection

    conn = get_connection("ap")
    try:
        where = "WHERE updated_at >= NOW() - INTERVAL '1 day'" if incremental else ""
        cur = conn.execute(f"""
            SELECT vendor_name, COUNT(*) AS invoice_count
              FROM invoices
              {where}
              GROUP BY vendor_name
              ORDER BY vendor_name
        """)
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    count = 0
    for row in rows:
        vendor = row["vendor_name"] or "Unknown"
        content = f"Vendor: {vendor}\nInvoice count: {row['invoice_count']}"
        metadata = {"vendor_name": vendor, "invoice_count": row["invoice_count"]}
        rid = store.upsert("vendor_kb", content, metadata,
                           source_key=f"vendor:{vendor}")
        if rid is not None:
            count += 1

    return count

def main():
    parser = argparse.ArgumentParser(description="RAG vector store indexer")
    parser.add_argument("--full", action="store_true", help="Index all rows")
    parser.add_argument("--incremental", action="store_true", help="Index only last 24h")
    args = parser.parse_args()

    if not args.full and not args.incremental:
        parser.print_help()
        sys.exit(1)

    mode = "full" if args.full else "incremental"
    logger.info("Starting RAG indexer (%s mode)", mode)

    store = _get_vector_store()
    logger.info("pgvector available: True")

    # Index incidents
    logger.info("Indexing incidents...")
    inc_count = _index_incidents(store, incremental=args.incremental)
    logger.info("Indexed %d incidents", inc_count)

    # Index vendors
    logger.info("Indexing vendors...")
    ven_count = _index_vendors(store, incremental=args.incremental)
    logger.info("Indexed %d vendors", ven_count)

    # Index closed cases (precedent for the O&M case agent)
    logger.info("Indexing closed cases...")
    case_count = _index_cases(store, incremental=args.incremental)
    logger.info("Indexed %d closed cases", case_count)

    logger.info("RAG indexing complete: %d incidents + %d vendors + %d cases",
                inc_count, ven_count, case_count)

    # Persist last-run status to office_manager_db (read by dashboard)
    try:
        from core.job_status import write_status
        write_status("rag_index", "ok", {
            "mode": mode,
            "incidents_indexed": inc_count,
            "vendors_indexed": ven_count,
            "cases_indexed": case_count,
            "total_indexed": inc_count + ven_count + case_count,
            "errors": 0,
        })
        logger.info("RAG index status persisted to system_job_status")
    except Exception as exc:
        logger.warning("Could not persist RAG index status: %s", exc)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()