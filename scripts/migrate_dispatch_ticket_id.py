#!/usr/bin/env python3
"""Session 31 migration: add ticket_id column to dispatch_log."""
import sys
sys.path.insert(0, ".")
from db.connection import get_connection

conn = get_connection("om")
rows = conn.execute(
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_name = 'dispatch_log' AND column_name = 'ticket_id'"
).fetchall()

if rows:
    print("ticket_id already exists — nothing to do")
else:
    conn.execute("ALTER TABLE dispatch_log ADD COLUMN ticket_id UUID DEFAULT gen_random_uuid()")
    conn.execute("UPDATE dispatch_log SET ticket_id = gen_random_uuid() WHERE ticket_id IS NULL")
    conn.commit()
    print("Migration complete: ticket_id added to dispatch_log")

conn.close()
