"""
db_init.py — Cloud SQL shim for O&M Manager.

Schema is managed by db/schema_postgres.sql (applied once during infrastructure setup).
Preserves the same API as the original SQLite version so agent scripts need no changes.
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))
from db.connection import get_connection

_MODULE = "om"

def get_db_path():
    """Legacy stub — no longer meaningful with Cloud SQL."""
    return None

def init_db(conn=None):
    """
    Return a connection to the OM database.
    If conn is provided, return it unchanged (schema is managed externally).
    If conn is None, open a new connection via get_connection().
    """
    if conn is None:
        conn = get_connection(_MODULE)
    return conn

def open_db(config=None):
    """Return (conn, None, None) — drop-in for the old copy-to-tmp version."""
    return get_connection(_MODULE), None, None

def save_db(conn, dest_db=None, tmp_db=None):
    """Commit and close — replaces the old copy-tmp-back-to-dest dance."""
    conn.commit()
    conn.close()

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    conn = init_db()
    cur = conn.execute("SELECT COUNT(*) AS n FROM site_registry")
    row = cur.fetchone()
    print(f"OM site_registry table: {row['n']} rows")
    conn.close()