"""Quick check: does local_site_avg_pct exist in incident_tracker?"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg2
from db.connection import cloud_sql_proxy_port
import subprocess

# Get password from Secret Manager
r = subprocess.run(["gcloud", "secrets", "versions", "access", "latest",
                    "--secret", "db-password", "--project", "your-gcp-project-id"],
                   capture_output=True, text=True)
password = r.stdout.strip()

conn = psycopg2.connect(host="127.0.0.1", port=cloud_sql_proxy_port(), user="sipp_app", password=password, dbname="om_db", connect_timeout=10)
cur = conn.cursor()
cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='incident_tracker' ORDER BY ordinal_position")
for row in cur.fetchall():
    print(row[0])
conn.close()