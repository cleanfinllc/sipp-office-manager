#!/usr/bin/env python3
"""Purge all routing_example rows from the RAG vector store.

Run once to remove poisoned routing examples that were saved before the
confirmation-word and minimum-length gates were added (Fix 1B(b)).

Usage:
    python scripts/cloud-sql-proxy.py start   # if using Cloud SQL
    python scripts/purge_routing_examples.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

def main() -> None:
    from db.connection import get_connection

    conn = get_connection("office_manager")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM rag_documents WHERE doc_type = 'routing_example'")
            deleted = cur.rowcount
        conn.commit()
        print(f"✓ Purged {deleted} routing_example rows from rag_documents.")
    finally:
        conn.close()

if __name__ == "__main__":
    main()