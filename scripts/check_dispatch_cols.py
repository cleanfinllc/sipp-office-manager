#!/usr/bin/env python3
from db.connection import get_connection
conn = get_connection("om")
rows = conn.execute(
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_name = 'dispatch_log' ORDER BY ordinal_position"
).fetchall()
for r in rows:
    print(r["column_name"])
conn.close()
