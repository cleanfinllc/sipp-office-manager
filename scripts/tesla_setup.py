#!/usr/bin/env python3
"""One-time Tesla Fleet API setup — writes TESLA_* values to .env.local and
verifies live Powerwall access THROUGH the adapter (so adapter defects surface
now, not at 06:50 tomorrow). Secrets are prompted hidden and never printed.

Two modes:
  1) You already have a refresh token  → paste it (hidden)
  2) Mint one via browser OAuth        → requires http://localhost:8123/callback
     registered as a redirect URI on your app at developer.tesla.com

Usage:  python3 scripts/tesla_setup.py
"""
import getpass
import http.server
import json
import sys
import threading
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))   # so `core.*` resolves when run as a script

from core.browser import open_url
ENV = ROOT / ".env.local"
AUTH_BASE = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3"
REDIRECT = "http://localhost:8123/callback"
SCOPES = "openid offline_access energy_device_data"

def _exchange(client_id: str, client_secret: str, code: str) -> dict:
    """authorization_code → tokens; on 400, print Tesla's error body (it names
    the exact cause: invalid_grant=expired/used code, invalid_client=bad
    secret, redirect_uri mismatch, etc.)."""
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code", "client_id": client_id,
        "client_secret": client_secret, "code": code,
        "redirect_uri": REDIRECT, "audience": "https://fleet-api.prd.na.vn.cloud.tesla.com",
    }).encode()
    req = urllib.request.Request(f"{AUTH_BASE}/token", data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        return json.load(urllib.request.urlopen(req))
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:400]
        print(f"\n  TOKEN EXCHANGE FAILED (HTTP {e.code}):\n  {detail}\n")
        raise SystemExit(1)


def mint_refresh_token(client_id: str, client_secret: str) -> str:
    result = {}
    done = threading.Event()
    class CB(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            code = (q.get("code") or [""])[0]
            if not code:
                self.send_response(400); self.end_headers()
                self.wfile.write(b"No code in callback"); return
            # exchange IMMEDIATELY — Tesla auth codes are short-lived
            try:
                result["tok"] = _exchange(client_id, client_secret, code)
                msg = b"<h2>Tesla authorized - tokens received. Return to the terminal.</h2>"
            except SystemExit:
                msg = b"<h2>Token exchange failed - see terminal.</h2>"
            self.send_response(200); self.end_headers()
            self.wfile.write(msg)
            done.set()
        def log_message(self, *a): pass
    srv = http.server.HTTPServer(("127.0.0.1", 8123), CB)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = (f"{AUTH_BASE}/authorize?response_type=code&client_id={client_id}"
           f"&redirect_uri={urllib.parse.quote(REDIRECT, safe='')}"
           f"&scope={urllib.parse.quote(SCOPES)}&state=sipp")
    print("\n  Open this URL, log in with the TESLA account that owns the Powerwall, approve:")
    print(f"   {url}\n")
    open_url(url)
    print("  Waiting for the browser callback (exchange happens automatically)...")
    if not done.wait(timeout=300):
        srv.shutdown()
        code = input("  Callback not received — paste the ?code= value from the browser URL: ").strip()
        result["tok"] = _exchange(client_id, client_secret, code)
    srv.shutdown()
    tok = result.get("tok") or {}
    if "refresh_token" not in tok:
        print("  No refresh_token in response:", {k: v for k, v in tok.items() if k != "access_token"})
        raise SystemExit(1)
    return tok["refresh_token"]

def main():
    print("Tesla Fleet API setup (values hidden as you type)")
    from core.env_local import format_env_local_line, read_env_local
    # compose-style read: a `$` in the secret is stored `$$` in .env.local
    saved = {k: v for k, v in read_env_local(ENV).items() if k.startswith("TESLA_")}
    def ask(label, key):
        if saved.get(key):
            keep = input(f"  {label}: reuse saved value? [Y/n]: ").strip().lower()
            if keep != "n":
                return saved[key]
        return getpass.getpass(f"  {label}: ").strip()
    client_id = ask("Client ID", "TESLA_CLIENT_ID")
    client_secret = ask("Client Secret", "TESLA_CLIENT_SECRET")
    have = input("  Do you already have a refresh token? [y/N]: ").strip().lower()
    if have == "y":
        refresh = getpass.getpass("  Refresh Token: ").strip()
    else:
        refresh = mint_refresh_token(client_id, client_secret)
        print("  Refresh token minted.")

    # write env FIRST so the adapter (env-driven) can be used for verification
    lines = ENV.read_text().splitlines() if ENV.exists() else []
    keep = [l for l in lines if not l.startswith("TESLA_")]
    keep += [format_env_local_line("TESLA_CLIENT_ID", client_id),
             format_env_local_line("TESLA_CLIENT_SECRET", client_secret),
             format_env_local_line("TESLA_REFRESH_TOKEN", refresh)]
    ENV.write_text("\n".join(keep) + "\n")

    import os
    import sys
    sys.path.insert(0, str(ROOT))
    # The token store takes precedence over env, so a stale entry here would
    # shadow the token just minted. Replace it outright.
    from core.providers.monitoring.local_overlay import reset_section
    reset_section("tesla", {"refresh_token": refresh})
    os.environ.update({"TESLA_CLIENT_ID": client_id,
                       "TESLA_CLIENT_SECRET": client_secret,
                       "TESLA_REFRESH_TOKEN": refresh})
    sys.path.insert(0, str(ROOT))
    from core.providers.monitoring.factory import get_monitoring_provider
    p = get_monitoring_provider("tesla")
    sites = p.list_sites()
    print(f"\n  Verified via adapter — {len(sites)} energy site(s):")
    sid = None
    for s in sites:
        sid = s.get("site_id")
        print(f"    energy_site_id={sid}  name={s.get('name')}")
    if len(sites) == 1 and sid:
        keep = [l for l in ENV.read_text().splitlines() if not l.startswith("TESLA_ENERGY_SITE_ID")]
        keep.append(format_env_local_line("TESLA_ENERGY_SITE_ID", str(sid)))
        ENV.write_text("\n".join(keep) + "\n")
        print(f"  Pinned TESLA_ENERGY_SITE_ID={sid}")
    print(f"\n  Wrote TESLA_* values to {ENV} (gitignored). Done.")

if __name__ == "__main__":
    main()
