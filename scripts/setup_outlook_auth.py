#!/usr/bin/env python3
"""One-time Outlook 365 OAuth setup via device code flow."""
import json
import sys
import time
from pathlib import Path

try:
    import msal
except ImportError:
    print("ERROR: Run: pip install msal")
    sys.exit(1)

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from core.config_loader import get_config

tenant_cfg  = get_config("tenant")
tenant_id   = tenant_cfg.get("ms_tenant_id") or input("Azure AD tenant ID: ").strip()
client_id   = tenant_cfg.get("ms_client_id") or input("App client ID: ").strip()
client_secret = tenant_cfg.get("ms_client_secret", "")

SCOPES = ["https://graph.microsoft.com/Mail.ReadWrite",
          "https://graph.microsoft.com/Mail.Send"]

PURPOSES = ["invoicing", "ar", "ap", "om", "cash"]

for purpose in PURPOSES:
    token_path = REPO / "credentials" / f"token-{purpose}-outlook.json"
    print(f"\n=== Setting up token for purpose: {purpose} ===")
    app = msal.PublicClientApplication(
        client_id, authority=f"https://login.microsoftonline.com/{tenant_id}"
    )
    flow = app.initiate_device_flow(scopes=SCOPES)
    print(flow["message"])
    tokens = app.acquire_token_by_device_flow(flow)
    if "error" in tokens:
        print(f"ERROR: {tokens}")
        sys.exit(1)
    tokens["expires_at"] = time.time() + tokens.get("expires_in", 3600) - 60
    token_path.write_text(json.dumps(tokens, indent=2))
    print(f"  Token saved → {token_path}")
    cont = input("Press Enter for next purpose, or 'q' to quit: ")
    if cont.strip().lower() == "q":
        break

print("\nDone. Upload tokens to Secret Manager:")
print("  python deploy.py --stack <stack> --cloud gcp --action secrets")