#!/usr/bin/env python3
"""One-time Enphase v4 OAuth setup — obtains the refresh token and writes
all four ENPHASE_* values to .env.local (never printed, never committed).

Prereqs (from developer-v4.enphase.com → your Application):
  API Key, Client ID, Client Secret, redirect URI http://localhost:8123/callback

Usage:
  python3 scripts/enphase_oauth_setup.py
Then approve in the browser as the Enlighten HOMEOWNER account of the residential portfolio.
"""
import base64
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
AUTH_URL = "https://api.enphaseenergy.com/oauth/authorize"
TOKEN_URL = "https://api.enphaseenergy.com/oauth/token"
REDIRECT = "http://localhost:8123/callback"

def main():
    print("Enphase v4 OAuth setup (values are hidden as you type)")
    api_key = getpass.getpass("  API Key: ").strip()
    client_id = getpass.getpass("  Client ID: ").strip()
    client_secret = getpass.getpass("  Client Secret: ").strip()

    code_holder = {}
    class CB(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            code_holder["code"] = (q.get("code") or [""])[0]
            self.send_response(200); self.end_headers()
            self.wfile.write(b"<h2>Enphase authorized - return to the terminal.</h2>")
        def log_message(self, *a): pass

    srv = http.server.HTTPServer(("127.0.0.1", 8123), CB)
    threading.Thread(target=srv.handle_request, daemon=True).start()

    url = (f"{AUTH_URL}?response_type=code&client_id={client_id}"
           f"&redirect_uri={urllib.parse.quote(REDIRECT, safe='')}")
    print("\n  Opening browser — log in as the residential portfolio's HOMEOWNER Enlighten account and Approve.")
    print(f"  (If no browser opens, visit:\n   {url})\n")
    open_url(url)
    input("  Press Enter AFTER the browser shows 'Enphase authorized'... ")
    srv.server_close()
    code = code_holder.get("code", "").strip()
    if not code:
        code = input("  Callback not captured — paste the ?code= value from the browser URL: ").strip()

    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    req = urllib.request.Request(
        f"{TOKEN_URL}?grant_type=authorization_code"
        f"&redirect_uri={urllib.parse.quote(REDIRECT, safe='')}&code={code}",
        method="POST", headers={"Authorization": f"Basic {basic}"})
    tok = json.load(urllib.request.urlopen(req))
    refresh = tok["refresh_token"]
    access = tok["access_token"]

    # smoke: list systems
    sysreq = urllib.request.Request(
        f"https://api.enphaseenergy.com/api/v4/systems?key={api_key}",
        headers={"Authorization": f"Bearer {access}"})
    systems = json.load(urllib.request.urlopen(sysreq)).get("systems", [])
    print(f"\n  Authorized OK — {len(systems)} system(s) visible:")
    for s in systems:
        print(f"    system_id={s.get('system_id')}  name={s.get('name')}")

    lines = ENV.read_text().splitlines() if ENV.exists() else []
    keep = [l for l in lines if not l.startswith("ENPHASE_")]
    from core.env_local import format_env_local_line   # `$` -> `$$` for compose
    keep += [format_env_local_line("ENPHASE_API_KEY", api_key),
             format_env_local_line("ENPHASE_CLIENT_ID", client_id),
             format_env_local_line("ENPHASE_CLIENT_SECRET", client_secret),
             format_env_local_line("ENPHASE_REFRESH_TOKEN", refresh)]
    if len(systems) == 1:
        keep.append(format_env_local_line("ENPHASE_SYSTEM_ID", str(systems[0].get("system_id"))))
    ENV.write_text("\n".join(keep) + "\n")

    # The token store takes precedence over env, so a stale entry here would
    # shadow the token just minted. Replace it outright.
    import sys as _sys
    _sys.path.insert(0, str(ROOT))
    from core.providers.monitoring.local_overlay import reset_section
    reset_section("enphase", {"refresh_token": refresh})
    print(f"\n  Wrote 4-5 ENPHASE_* values to {ENV} (gitignored). Done.")

if __name__ == "__main__":
    main()
