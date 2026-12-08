"""
Step 0 — Plaid Setup (ONE-TIME per bank)

Walks through Plaid Link for each bank in bank-config.json, gets an access token,
lists all accounts, and lets you map each account to the correct LLC + control/operating role.

Saves results to: credentials/plaid-tokens.json
That file is read by 1_fetch_balances.py --plaid on every monthly run.

Run this once when setting up, and again only if you need to re-connect a bank.

Usage:
  python scripts/0_plaid_setup.py               # set up all banks
  python scripts/0_plaid_setup.py --bank bank_1  # re-do one bank only
"""

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

BASE_DIR   = Path(__file__).parent.parent
SCRIPT_DIR = Path(__file__).parent

# -- Company config -----------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
from core.config_loader import get_config
_company     = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))

# Local-first: real values live under config/local/ (gitignored).
from core.config_loader import config_path
from core.browser import open_url
BANKS_FILE    = config_path("banks.json")
ENTITIES_FILE = config_path("entities.json")
PLAID_CONFIG_FILE = config_path("plaid-config.json")
PLAID_TOKENS_FILE = Path(__file__).resolve().parent.parent.parent.parent / "credentials" / "plaid-tokens.json"

LINK_PORT = 8765  # local port for the OAuth callback server

# ── Dependency check ──────────────────────────────────────────────

def check_plaid():
    try:
        import plaid  # noqa: F401 — availability probe
        from plaid.api import plaid_api  # noqa: F401 — availability probe
        return True
    except ImportError:
        print("plaid-python not installed. Run:")
        print("  pip install plaid-python --break-system-packages")
        sys.exit(1)

def load_plaid_client():
    check_plaid()
    from plaid import ApiClient, Configuration, Environment
    from plaid.api import plaid_api

    if not PLAID_CONFIG_FILE.exists():
        print(f"ERROR: {PLAID_CONFIG_FILE} not found.")
        print("Copy scripts/plaid_config_template.json → scripts/plaid_config.json")
        print("and fill in your Plaid client_id and secret.")
        sys.exit(1)

    with open(PLAID_CONFIG_FILE, encoding="utf-8") as f:
        plaid_cfg = json.load(f)

    cid = plaid_cfg.get("client_id", "")
    sec = plaid_cfg.get("secret", "")
    if cid.startswith("FILL_IN") or cid.startswith("YOUR_") or not cid or \
       sec.startswith("FILL_IN") or sec.startswith("YOUR_") or not sec:
        print("ERROR: plaid-config.json still has placeholder values.")
        print("Get your credentials from https://dashboard.plaid.com/")
        sys.exit(1)

    env_str = plaid_cfg.get("environment", "production").lower()
    env_map = {
        "sandbox":     Environment.Sandbox,
        "production":  Environment.Production,
    }
    env = env_map.get(env_str, Environment.Production)

    configuration = Configuration(
        host=env,
        api_key={
            "clientId": plaid_cfg["client_id"],
            "secret":   plaid_cfg["secret"],
        }
    )
    api_client = ApiClient(configuration)
    return plaid_api.PlaidApi(api_client), plaid_cfg

# ── Plaid Link local server ───────────────────────────────────────

class _LinkHandler(BaseHTTPRequestHandler):
    """Serves the Plaid Link page and captures the public_token callback."""
    link_token = ""
    result     = {}
    done       = threading.Event()

    def log_message(self, format, *args):
        pass  # suppress server access logs

    def do_GET(self):
        if self.path == "/":
            html = self._link_html()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode())
        elif self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()

    def do_POST(self):
        if self.path == "/exchange":
            length = int(self.headers.get("Content-Length", 0))
            body   = self.rfile.read(length)
            data   = json.loads(body)
            _LinkHandler.result = data
            _LinkHandler.done.set()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

    def _link_html(self):
        token = _LinkHandler.link_token
        return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>{COMPANY_NAME} -- Plaid Bank Connection</title>
  <style>
    body {{ font-family: Calibri, sans-serif; max-width: 500px; margin: 60px auto; text-align: center; }}
    h2   {{ color: #1F3864; }}
    p    {{ color: #555; }}
    button {{ background: #2E75B6; color: white; border: none; padding: 14px 32px;
              font-size: 16px; border-radius: 6px; cursor: pointer; }}
    button:hover {{ background: #1F3864; }}
    #status {{ margin-top: 24px; color: #276221; font-size: 18px; display: none; }}
  </style>
</head>
<body>
  <h2>{COMPANY_NAME} -- Connect Bank Account</h2>
  <p>Click the button below, then log in to your bank.<br>
     Return to the terminal when done.</p>
  <button id="open-link">Connect Bank Account</button>
  <div id="status">✓ Connected! You can close this tab and return to the terminal.</div>
  <script src="https://cdn.plaid.com/link/v2/stable/link-initialize.js"></script>
  <script>
    const handler = Plaid.create({{
      token: '{token}',
      onSuccess: function(public_token, metadata) {{
        fetch('/exchange', {{
          method: 'POST',
          headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{public_token: public_token, metadata: metadata}})
        }}).then(() => {{
          document.getElementById('open-link').style.display = 'none';
          document.getElementById('status').style.display   = 'block';
        }});
      }},
      onExit: function(err, metadata) {{
        document.body.innerHTML = '<h2 style="color:#9C0006">Connection cancelled.</h2><p>Close this tab and re-run the setup script.</p>';
      }}
    }});
    document.getElementById('open-link').addEventListener('click', function() {{
      handler.open();
    }});
  </script>
</body>
</html>"""

def run_plaid_link(client, bank_name: str) -> str:
    """
    Creates a Plaid link_token, opens the local Link page in the browser,
    waits for the user to authenticate, then returns the public_token.
    """
    from plaid.model.link_token_create_request import LinkTokenCreateRequest
    from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
    from plaid.model.products import Products
    from plaid.model.country_code import CountryCode

    request = LinkTokenCreateRequest(
        products=[Products("transactions")],  # 'transactions' scope enables balance reads
        client_name=f"{COMPANY_NAME} Cash Management",
        country_codes=[CountryCode("US")],
        language="en",
        user=LinkTokenCreateRequestUser(
            client_user_id=_company.get("plaid_client_user_id", "sipp-office-manager")
        ),
    )
    response = client.link_token_create(request)
    link_token = response["link_token"]

    # Reset handler state
    _LinkHandler.link_token = link_token
    _LinkHandler.result     = {}
    _LinkHandler.done.clear()

    # Start local server in background thread
    server = HTTPServer(("localhost", LINK_PORT), _LinkHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = f"http://localhost:{LINK_PORT}/"
    print(f"\n  Opening Plaid Link for: {bank_name}")
    print(f"  URL: {url}")
    print("  → Log in to your bank account when prompted.")
    print("  → Return here when the browser shows ✓ Connected.")
    open_url(url)

    _LinkHandler.done.wait(timeout=300)
    server.shutdown()

    if not _LinkHandler.result.get("public_token"):
        print("\nERROR: Did not receive a public_token (timed out or cancelled).")
        sys.exit(1)

    return _LinkHandler.result["public_token"]

# ── Account mapping ───────────────────────────────────────────────

def list_accounts(client, access_token: str) -> list:
    from plaid.model.accounts_get_request import AccountsGetRequest
    response = client.accounts_get(AccountsGetRequest(access_token=access_token))
    return response["accounts"]

def select_account(accounts: list, prompt: str) -> str:
    """Print numbered account list and let user pick one by number."""
    print(f"\n  {prompt}")
    for i, acct in enumerate(accounts, 1):
        name    = acct["name"]
        mask    = acct["mask"] or "????"
        subtype = acct["subtype"]
        bal     = acct["balances"]["current"]
        bal_str = f"${bal:,.2f}" if bal is not None else "n/a"
        print(f"    [{i}] {name}  (•••{mask})  {subtype}  current={bal_str}")
    while True:
        raw = input("  Enter number: ").strip()
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(accounts):
                return accounts[idx]["account_id"]
        except ValueError:
            pass
        print("  Invalid — enter a number from the list above.")

# ── Main setup flow ───────────────────────────────────────────────

def setup_bank(client, bank_key: str, bank_cfg: dict, llcs_at_bank: list,
               all_llc_cfg: dict, existing_tokens: dict) -> dict:
    """Run Plaid Link for one bank, map accounts to LLCs, return token dict."""
    bank_name  = bank_cfg["name"]

    print()
    print("=" * 60)
    print(f"  Setting up: {bank_name}  ({bank_key})")
    print(f"  LLCs at this bank: {len(llcs_at_bank)}")
    for llc in llcs_at_bank:
        print(f"    • {llc}")
    print("=" * 60)

    # Run Plaid Link
    public_token = run_plaid_link(client, bank_name)

    # Exchange for access token
    from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest
    exchange_response = client.item_public_token_exchange(
        ItemPublicTokenExchangeRequest(public_token=public_token)
    )
    access_token = exchange_response["access_token"]
    item_id      = exchange_response["item_id"]
    print(f"\n  ✓ Access token obtained  (item_id: {item_id})")

    # List all accounts at this bank
    accounts = list_accounts(client, access_token)
    print(f"  Found {len(accounts)} account(s) at {bank_name}.")

    bank_tokens = {"access_token": access_token, "item_id": item_id, "llcs": {}}

    for llc in llcs_at_bank:
        print(f"\n  ── {llc} ──")
        ctrl_id = select_account(accounts, f"Which account is the CONTROL account for {llc}?")
        oper_id = select_account(accounts, f"Which account is the OPERATING account for {llc}?")
        bank_tokens["llcs"][llc] = {
            "control_account_id":   ctrl_id,
            "operating_account_id": oper_id,
        }
        print(f"  ✓ Mapped: control={ctrl_id[:8]}...  operating={oper_id[:8]}...")

    return bank_tokens

def main():
    parser = argparse.ArgumentParser(description=f"{COMPANY_NAME} -- Plaid one-time setup")
    parser.add_argument("--bank", help="Only set up this bank key (e.g. bank_1). Omit for all.")
    args = parser.parse_args()

    client, _ = load_plaid_client()

    # Load banks config
    with open(BANKS_FILE, encoding="utf-8") as f:
        banks_cfg = json.load(f)
    banks_by_id = {b["id"]: b for b in banks_cfg["banks"]}

    # Load entities config
    with open(ENTITIES_FILE, encoding="utf-8") as f:
        entities_cfg = json.load(f)

    # Load existing tokens (preserve banks we're not re-doing)
    existing_tokens = {}
    if PLAID_TOKENS_FILE.exists():
        with open(PLAID_TOKENS_FILE, encoding="utf-8") as f:
            existing_tokens = json.load(f)

    # Group LLCs by bank. Not every entity has one: a cash-purchase residential
    # portfolio has no debt and no bank connection, and `entity["bank_id"]`
    # raised KeyError on it — which aborted Plaid setup for EVERY bank, not just
    # that entity's.
    banks_to_llcs: dict[str, list] = {}
    skipped_no_bank: list[str] = []
    for entity in entities_cfg["entities"]:
        bk = entity.get("bank_id")
        if not bk:
            skipped_no_bank.append(entity.get("legal_name", "<unnamed>"))
            continue
        banks_to_llcs.setdefault(bk, []).append(entity["legal_name"])
    if skipped_no_bank:
        print(f"  (no bank_id, skipped: {', '.join(skipped_no_bank)})")

    bank_keys = [args.bank] if args.bank else list(banks_to_llcs.keys())
    unknown = [b for b in bank_keys if b not in banks_by_id]
    if unknown:
        print(f"ERROR: unknown bank key(s) {unknown}. "
              f"Known: {sorted(banks_by_id)}")
        sys.exit(1)

    print()
    print("╔══════════════════════════════════════════════════════════╗")
    print(f"║  {COMPANY_NAME} -- Plaid Bank Connection Setup               ║")
    print("╠══════════════════════════════════════════════════════════╣")
    print("║  You will be guided through Plaid Link for each bank.    ║")
    print("║  Log in to each bank using your ONLINE BANKING login.    ║")
    print("║  Tokens are saved locally and never sent anywhere.       ║")
    print("╚══════════════════════════════════════════════════════════╝")

    new_tokens = dict(existing_tokens)  # carry forward any existing

    for bank_key in bank_keys:
        if bank_key not in banks_by_id:
            print(f"\nWARNING: {bank_key} not found in config/banks.json — skipping.")
            continue
        if bank_key not in banks_to_llcs:
            print(f"\nWARNING: No LLCs mapped to {bank_key} in config/entities.json — skipping.")
            continue
        bank_cfg  = banks_by_id[bank_key]
        llcs      = banks_to_llcs[bank_key]
        bank_data = setup_bank(client, bank_key, bank_cfg, llcs, {}, existing_tokens)
        new_tokens[bank_key] = bank_data

        # Auto-save access token into config/plaid-config.json
        with open(PLAID_CONFIG_FILE, encoding="utf-8") as f:
            plaid_cfg = json.load(f)
        plaid_cfg.setdefault("access_tokens", {})[bank_key] = bank_data["access_token"]
        with open(PLAID_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(plaid_cfg, f, indent=2)
        print(f"  ✓ Access token for {bank_key} saved to config/plaid-config.json")

    # Save detailed tokens
    PLAID_TOKENS_FILE.parent.mkdir(exist_ok=True)
    with open(PLAID_TOKENS_FILE, "w", encoding="utf-8") as f:
        json.dump(new_tokens, f, indent=2)

    print()
    print("=" * 60)
    print("  ✓ Plaid setup complete.")
    print("    Access tokens → config/plaid-config.json")
    print(f"    Account maps  → {PLAID_TOKENS_FILE}")
    print("  Run monthly analysis with:  python scripts/1_fetch_balances.py --month YYYY-MM --plaid")
    print("=" * 60)

if __name__ == "__main__":
    main()
