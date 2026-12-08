"""Add local_site_avg_pct column as sipp_app (now owns the table)."""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg2
from db.connection import cloud_sql_proxy_port
import subprocess

# Get sipp_app password from Secret Manager
r = subprocess.run(["gcloud", "secrets", "versions", "access", "latest",
                    "--secret", "db-password", "--project", "your-gcp-project-id"],
                   capture_output=True, text=True)
password = r.stdout.strip()

conn = psycopg2.connect(host="127.0.0.1", port=cloud_sql_proxy_port(), user="sipp_app", password=password, dbname="om_db", connect_timeout=10)
conn.autocommit = True
cur = conn.cursor()

# Check owner
cur.execute("SELECT tableowner FROM pg_tables WHERE tablename='incident_tracker'")
owner = cur.fetchone()[0]
print(f"Table owner: {owner}")

# Add column
cur.execute("ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS local_site_avg_pct DOUBLE PRECISION")
print("[OK] Added local_site_avg_pct column")

# Verify
cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='incident_tracker' AND column_name='local_site_avg_pct'")
result = cur.fetchall()
print(f"Column exists: {len(result) > 0}")

conn.close()
print("[OK] Done")
