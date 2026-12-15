"""
db_init.py — Cloud SQL shim for AR Checker.

Schema is managed by db/schema_postgres.sql (applied once during infrastructure setup).
Preserves the same API as the original SQLite version so agent scripts need no changes.
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))
from db.connection import get_connection

_MODULE = "ar"

def init_db(config=None):
    """No-op: Cloud SQL schema is applied once during infrastructure setup."""
    return True

def get_db(db_path=None):
    """Return a connection — drop-in for the old SQLite get_db()."""
    return get_connection(_MODULE)

def open_db(config=None):
    """Return (conn, None, None) — drop-in for the old copy-to-tmp version."""
    return get_connection(_MODULE), None, None

def save_db(conn, dest_db=None, tmp_db=None):
    """Commit and close — replaces the old copy-tmp-back-to-dest dance."""
    conn.commit()
    conn.close()

def get_db_paths(config=None):
    """Legacy stub — no longer meaningful with Cloud SQL."""
    return None, None

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    conn = get_db()
    cur = conn.execute("SELECT COUNT(*) AS n FROM ppa_invoices")
    row = cur.fetchone()
    print(f"AR ppa_invoices table: {row['n']} rows")
    conn.close()