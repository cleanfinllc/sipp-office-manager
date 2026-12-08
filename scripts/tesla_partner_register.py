#!/usr/bin/env python3
"""One-time Tesla Fleet API partner registration (fixes HTTP 412).

Prereq: the PUBLIC key (credentials/com.tesla.3p.public-key.pem) must be
served at  https://<DOMAIN>/.well-known/appspecific/com.tesla.3p.public-key.pem
where <DOMAIN> is an Allowed Origin of your Tesla developer app.

Usage:  python3 scripts/tesla_partner_register.py <DOMAIN>
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUTH = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
API = "https://fleet-api.prd.na.vn.cloud.tesla.com"

def env():
    sys.path.insert(0, str(ROOT))
    from core.env_local import apply_env_local   # compose `$$` -> `$`
    apply_env_local(ROOT / ".env.local")

def main():
    if len(sys.argv) != 2:
        print(__doc__); sys.exit(1)
    domain = sys.argv[1].strip().lower()
    env()
    cid, sec = os.environ["TESLA_CLIENT_ID"], os.environ["TESLA_CLIENT_SECRET"]
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials", "client_id": cid, "client_secret": sec,
        "scope": "openid energy_device_data",
        "audience": API,
    }).encode()
    req = urllib.request.Request(AUTH, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        partner_token = json.load(urllib.request.urlopen(req))["access_token"]
    except urllib.error.HTTPError as e:
        print(f"partner token failed HTTP {e.code}: {e.read().decode()[:300]}"); sys.exit(1)
    req2 = urllib.request.Request(f"{API}/api/1/partner_accounts",
        data=json.dumps({"domain": domain}).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {partner_token}"})
    try:
        out = json.load(urllib.request.urlopen(req2))
        print("REGISTERED ✓"); print(json.dumps(out)[:300])
    except urllib.error.HTTPError as e:
        print(f"registration failed HTTP {e.code}: {e.read().decode()[:400]}"); sys.exit(1)

if __name__ == "__main__":
    main()
