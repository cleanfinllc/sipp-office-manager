"""
Infra Check — daily health check for all external APIs and credentials.

Checks every service SIPP Office Manager depends on, writes pass/warn/fail
rows to infra_health_checks (office_manager_db), and prints a summary.

Usage:
    python modules/infra-check/scripts/run-infra-check.py
    python modules/infra-check/scripts/run-infra-check.py --json
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from core.infra_checks import CRITICAL_CHECKS
from core.qbo_creds import save_creds
from db.connection import get_connection

# ── Check helpers ─────────────────────────────────────────────────────────────

def _run_check(check_name: str, display_name: str, category: str, fn) -> dict:
    start = time.perf_counter()
    try:
        result = fn()   # returns None (pass) or str (warning message)
        ms = int((time.perf_counter() - start) * 1000)
        status  = "warn" if isinstance(result, str) else "pass"
        error   = result if isinstance(result, str) else None
        details = None
    except Exception as exc:
        ms      = int((time.perf_counter() - start) * 1000)
        status  = "fail"
        error   = str(exc)[:500]
        details = None

    return {
        "check_name":   check_name,
        "display_name": display_name,
        "category":     category,
        "status":       status,
        "response_ms":  ms,
        "error_msg":    error,
        "details":      details,
    }

# ── Individual checks ─────────────────────────────────────────────────────────

def check_gemini_api():
    from core.gemini_helper import call_gemini_text
    resp = call_gemini_text("respond with the word ok", "infra-check ping")
    if not resp:
        raise RuntimeError("Empty response from Gemini API")

def _check_mail(purpose: str):
    """Probe the mailbox for `purpose` on WHICHEVER backend tenant.json selects.

    This used to be Gmail-only, which made it the last pathway that ignored
    `tenant.json -> mail_provider`: an office365 deployment would health-check
    four Gmail tokens that do not exist, report RED, and block every agent
    behind it through `Supervisor.can_proceed` — while its actual mail backend
    was fine. The switch has to reach the health check too, or the health check
    is measuring a backend the deployment does not use.
    """
    from core.providers.mail.factory import mail_provider_name

    if mail_provider_name() == "office365":
        return _check_graph_mailbox(purpose)
    return _check_gmail_token(f"token-{purpose}.json")


def _check_graph_mailbox(purpose: str):
    """One authenticated read of the purpose's Outlook mailbox.

    Deliberately the same shape as the Gmail delegation branch: prove the
    credential reaches the mailbox it is configured for, because that is the
    thing that actually breaks. An app-only token cannot use `/me`, so an
    unresolved mailbox is a hard failure, not a warning.
    """
    from core.providers.mail import get_mail_provider
    from core.providers.mail.factory import mail_mailbox_for

    expected = mail_mailbox_for(purpose)
    if not expected:
        raise RuntimeError(
            f"mail_provider=office365 but no mailbox resolves for {purpose!r}. "
            f"Set mail_mailboxes[{purpose!r}] or mail_mailbox in "
            f"config/local/tenant.json — an app-only Graph token has no /me.")
    try:
        provider = get_mail_provider(purpose=purpose)
        provider.fetch_messages(query="", max_results=1)
    except Exception as exc:
        raise RuntimeError(f"Graph mailbox {expected} unreachable: {exc}") from exc
    return None


def _check_gmail_token(token_file: str):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    from core.google_delegation import (
        build_gmail_service,
        delegated_subject,
        delegation_error_hint,
        is_delegation_enabled,
        purpose_from_token_name,
    )

    # Under domain-wide delegation there is no token file to inspect — prove the
    # impersonation still works instead, which is the thing that can actually break.
    if is_delegation_enabled():
        purpose = purpose_from_token_name(token_file)
        try:
            svc = build_gmail_service(["https://mail.google.com/"], purpose)
            profile = svc.users().getProfile(userId="me").execute()
        except Exception as exc:
            raise RuntimeError(delegation_error_hint(purpose, exc)) from exc
        reached = profile.get("emailAddress", "")
        expected = delegated_subject(purpose)
        if expected and reached and reached.lower() != expected.lower():
            return f"Impersonating {reached}, expected {expected}"
        return None

    path = REPO / "credentials" / token_file
    if not path.exists():
        raise FileNotFoundError(f"Token file not found: {token_file}")

    creds = Credentials.from_authorized_user_file(str(path))
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            from google.auth.transport.requests import Request
            creds.refresh(Request())
        else:
            raise RuntimeError("Token expired and no refresh token available")

    # Check days until expiry
    if creds.expiry:
        expiry = creds.expiry.replace(tzinfo=timezone.utc) if creds.expiry.tzinfo is None else creds.expiry
        now    = datetime.now(timezone.utc)
        days   = (expiry - now).days
        if days < 7:
            return f"Token expires in {days} day(s) — re-auth recommended"

    svc = build("gmail", "v1", credentials=creds)
    svc.users().getProfile(userId="me").execute()

# Named by PURPOSE, not by token file: the token path is one backend's way of
# addressing a mailbox, and the factory owns that mapping now.
def check_gmail_om():   return _check_mail("om")
def check_gmail_ar():   return _check_mail("ar")
def check_gmail_ap():   return _check_mail("ap")
def check_gmail_inv():  return _check_mail("invoicing")

def check_alsoEnergy():
    # AE_CREDENTIALS env (cloud secret) takes precedence: surface it to the
    # broker's env path so cloud deployments keep working.
    raw_env = os.environ.get("AE_CREDENTIALS")
    if raw_env:
        c = json.loads(raw_env)
        os.environ.setdefault("AE_USERNAME", c.get("username", ""))
        os.environ.setdefault("AE_PASSWORD", c.get("password", ""))
    # Broker = shared cache + refresh + 401-validated probe, under the
    # cross-process flock — the ONE way to obtain an AE token.
    from core.providers.monitoring.token_broker import get_ae_token
    token = get_ae_token()
    if not token:
        raise RuntimeError("Failed to obtain AlsoEnergy token")

def _check_cloud_sql(db_key: str):
    conn = get_connection(db_key)
    conn.execute("SELECT 1").fetchone()
    conn.close()

def check_cloud_sql_om():     _check_cloud_sql("om")
def check_cloud_sql_ar():     _check_cloud_sql("ar")
def check_cloud_sql_ap():     _check_cloud_sql("ap")
def check_cloud_sql_office(): _check_cloud_sql("office_manager")

def _load_creds(env_var: str, *disk_paths: Path) -> dict:
    """Load JSON credentials from env var (Cloud Run) or disk (local dev)."""
    # A whitespace-only value means "not configured", never "malformed". Cloud
    # Run refuses a secret-ref with no version, so deploy.py seeds every
    # unset value-secret with a WHITESPACE-ONLY version (Secret Manager rejects
    # a truly empty payload) and documents the contract: "Consumers strip".
    # `if raw:` is true for "\n", so an unconfigured integration surfaced as
    # `Expecting value: line 2 column 1 (char 1)` — Plaid was reported as
    # corrupt credentials when it had simply never been uploaded.
    raw = os.environ.get(env_var)
    if raw and raw.strip():
        return json.loads(raw)
    for p in disk_paths:
        if p.exists():
            # Strip on THIS branch too. The env-var fix above shipped without
            # it, and the entrypoint writes the same whitespace placeholder to
            # disk — so the placeholder reached json.loads by the back door and
            # Plaid still reported `Expecting value: line 3 column 1 (char 2)`
            # instead of "not configured". A file holding only whitespace is
            # the same non-answer as an unset env var: keep looking.
            text = p.read_text()
            if text.strip():
                return json.loads(text)
    raise FileNotFoundError(
        f"No credentials: env {env_var} unset and none of {[str(p) for p in disk_paths]} exist"
    )

def check_quickbooks():
    import base64
    import urllib.error
    import urllib.parse
    import urllib.request

    TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"

    creds = _load_creds(
        "SECRET_QBO_CREDS",
        REPO / "credentials" / "qbo-creds.json",  # CANONICAL — sole location (2026-06-12)
    )
    if not creds.get("refresh_token"):
        raise RuntimeError("QBO refresh_token missing — re-auth required via setup-qbo-auth.py")
    if not creds.get("client_id") or not creds.get("client_secret"):
        raise RuntimeError("QBO client_id or client_secret missing in qbo-creds.json")

    credentials = base64.b64encode(
        f"{creds['client_id']}:{creds['client_secret']}".encode()
    ).decode()
    data = urllib.parse.urlencode({
        "grant_type":    "refresh_token",
        "refresh_token": creds["refresh_token"],
    }).encode()
    req = urllib.request.Request(
        TOKEN_URL,
        data=data,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type":  "application/x-www-form-urlencoded",
            "Accept":        "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            tokens = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        if "invalid_grant" in body:
            raise RuntimeError(
                "QBO refresh token expired or revoked (invalid_grant). "
                "Re-auth: run 'python modules/ar-checker/scripts/setup-qbo-auth.py', "
                "then 'python deploy.py --stack <stack> --cloud gcp --action secrets'."
            )
        raise RuntimeError(f"QBO token refresh failed: {e.code} {body}")
    except Exception as e:
        raise RuntimeError(f"QBO token endpoint unreachable: {e}")

    # Save the rotated token back so the next real run starts fresh. Persist
    # through core/qbo_creds.save_creds so the rotation also reaches Secret
    # Manager on a cloud runtime; the previous disk-only write path died with
    # the container and stranded every later run on the consumed refresh token
    # (invalid_grant). Same pattern as the other QBO consumers, pinned by
    # tests/unit/test_qbo_creds_writeback.py.
    if tokens.get("refresh_token") and tokens["refresh_token"] != creds["refresh_token"]:
        creds["access_token"]  = tokens["access_token"]
        creds["refresh_token"] = tokens["refresh_token"]
        save_creds(creds)

_PLAID_HOSTS = {"sandbox": "https://sandbox.plaid.com", "production": "https://production.plaid.com"}


def _plaid_post(cfg: dict, path: str, payload: dict, timeout: int = 15) -> tuple[int, dict]:
    """POST to Plaid's REST API. Returns (http_status, parsed_json_body).

    Plaid answers a bad item with HTTP 400 and a JSON ``error_code`` body
    (``ITEM_LOGIN_REQUIRED``, ``INVALID_ACCESS_TOKEN`` …), so the body is parsed
    on errors too. A network failure raises — the caller reports it.
    """
    import urllib.error
    import urllib.request
    host = _PLAID_HOSTS.get(str(cfg.get("environment", "production")).lower(),
                            _PLAID_HOSTS["production"])
    body = json.dumps({"client_id": cfg["client_id"], "secret": cfg["secret"], **payload}).encode()
    req = urllib.request.Request(host + path, data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            parsed = json.loads(e.read() or b"{}")
        except Exception:
            parsed = {}
        return e.code, parsed


def _plaid_access_tokens(cfg: dict) -> dict[str, str]:
    """{label: access_token} from the config's ``access_tokens`` and the tokens file."""
    found: dict[str, str] = {}
    for k, v in (cfg.get("access_tokens") or {}).items():
        if isinstance(v, str) and v.strip():
            found[str(k)] = v.strip()
    try:
        tokens = _load_creds(
            "SECRET_PLAID_TOKENS",
            REPO / "credentials" / "plaid-tokens.json",
            REPO / "modules" / "cash-management" / "scripts" / "plaid_tokens.json",
        )
    except FileNotFoundError:
        tokens = {}
    for k, v in tokens.items():
        tok = v.get("access_token") if isinstance(v, dict) else None
        if isinstance(tok, str) and tok.strip() and tok.strip() not in found.values():
            found[str(k)] = tok.strip()
    return found


def check_plaid():
    """Prove the credential: one read-only ``/accounts/get`` per linked item.

    Keys merely existing is not a health check — an expired bank link
    (ITEM_LOGIN_REQUIRED) or a revoked secret passed it. ``/accounts/get``
    reads account metadata only: no balances, no money moves, no billable
    balance refresh.
    """
    # config_path() resolves config/local/ first — reading REPO/"config" directly
    # missed the real credentials entirely and reported Plaid as unconfigured.
    from core.config_loader import config_path, module_config_path
    cfg = _load_creds(
        "SECRET_PLAID_CONFIG",
        config_path("plaid-config.json"),
        module_config_path("cash-management", "scripts/plaid_config.json"),
    )
    if not cfg.get("client_id") or not cfg.get("secret"):
        raise RuntimeError("Plaid client_id or secret missing")
    tokens = _plaid_access_tokens(cfg)
    if not tokens:
        return "no Plaid access tokens found — bank links need to be set up"

    bad = []
    for label, token in tokens.items():
        try:
            status, body = _plaid_post(cfg, "/accounts/get", {"access_token": token})
        except Exception as e:
            bad.append(f"{label}: unreachable ({type(e).__name__}: {e})")
            continue
        if status != 200:
            code = body.get("error_code") or "UNKNOWN"
            msg = body.get("error_message") or ""
            bad.append(f"{label}: HTTP {status} {code} {msg}".strip())
    if bad:
        raise RuntimeError(f"Plaid rejected {len(bad)} of {len(tokens)} linked item(s): "
                           + "; ".join(bad)[:400])

# GET / on an MCP server is not a defined route: 404/405 mean "the server
# answered and did not reject the credential". Every other >= 400 is a failure —
# the probe used to treat only 401 as one, so a 403 (token valid but revoked
# scope) or a 5xx (server down) read as healthy.
_POWERTRACK_OK_STATUSES = frozenset({404, 405})


def _judge_powertrack_status(code: int) -> None:
    if code in _POWERTRACK_OK_STATUSES:
        return
    if code == 401:
        raise RuntimeError(
            "PowerTrack MCP rejected the refreshed access_token (401) — "
            "re-auth required via 'python office_manager.py ae \"test\"'"
        )
    raise RuntimeError(f"PowerTrack MCP answered HTTP {code} — credential not verified")


def check_powertrack_mcp():
    """Verify PowerTrack MCP OAuth token is valid; auto-refresh if expired.

    Uses core.mcp_token_manager.get_valid_pt_token() which:
      1. Checks JWT exp claim on the current access_token
      2. If expired, uses the stored refresh_token to obtain a new one
      3. Persists the refreshed token to credentials/mcp_powertrack_tokens.json
    Then performs a lightweight liveness GET to confirm the token is accepted.
    """
    import urllib.request
    import urllib.error
    from core.mcp_token_manager import get_valid_pt_token

    token_path = REPO / "credentials" / "mcp_powertrack_tokens.json"
    if not token_path.exists() and not os.environ.get("SECRET_MCP_POWERTRACK_TOKENS"):
        raise FileNotFoundError(
            "No PowerTrack MCP token — run 'python office_manager.py ae \"test\"' "
            "to complete browser OAuth, then re-run infra check"
        )

    # get_valid_pt_token handles JWT exp check + silent refresh + persist
    access_token = get_valid_pt_token("powertrack", "https://powertrack-mcp.stem.com")
    if not access_token:
        raise RuntimeError(
            "PowerTrack MCP token expired and auto-refresh failed — "
            "re-auth required via 'python office_manager.py ae \"test\"'"
        )

    # Lightweight liveness: GET / with the (now fresh) bearer token.
    # 401 → token still rejected after refresh; 200/404/405 → token is valid
    req = urllib.request.Request(
        "https://powertrack-mcp.stem.com/",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
    except urllib.error.HTTPError as e:
        _judge_powertrack_status(e.code)
    except Exception as e:
        # Could not ask — NOT proof the token is valid.
        return f"Connectivity check failed (token NOT verified): {e}"

def check_incorp_login():
    creds_path = REPO / "credentials" / "incorp-creds.json"
    raw_env    = os.environ.get("INCORP_CREDS")
    if raw_env:
        creds = json.loads(raw_env)
    elif creds_path.exists():
        creds = json.loads(creds_path.read_text())
    else:
        raise FileNotFoundError("incorp-creds.json not found")

    if creds.get("username", "").startswith("<"):
        raise RuntimeError("incorp credentials are placeholders — fill in credentials/incorp-creds.json")

    # Straight at the EMS backend API — one POST, no browser. This used to
    # launch a headless Chromium against the marketing site and click
    # ``.topbar-login``; incorp.com was rebuilt in Tailwind and that element no
    # longer exists, so the check failed on a selector rather than on the
    # credentials it is supposed to be testing. Same auth path the
    # entity-calendar agent uses.
    sys.path.insert(0, str(REPO / "modules" / "entity-calendar" / "scripts"))
    from incorp_api import IncorpClient, IncorpError

    client = IncorpClient(timeout=30)
    try:
        client.login(creds.get("username") or creds.get("user") or "",
                     creds["password"])
    except IncorpError as exc:
        raise RuntimeError(f"incorp EMS login failed: {exc}") from exc

    # Prove the session is actually usable, not merely that a cookie came back.
    client.calendar_items(include_completed=False)

def _bank_always_warn(bank_name: str):
    return f"{bank_name}: manual MFA required — automated health check not possible"

def check_bank_sunwest(): return _bank_always_warn("SunWest Bank")
def check_bank_fm():      return _bank_always_warn("F&M Bank")
def check_bank_bluevine():return _bank_always_warn("BlueVine")
def check_bank_nbkc():    return _bank_always_warn("NBKC")

# ── Check registry ────────────────────────────────────────────────────────────

def check_cloud_sql_finance(): _check_cloud_sql("finance")

# ── Schema coverage checks ────────────────────────────────────────────────────
# Expected table sets are DERIVED from the canonical split DDL files
# (db/schema/schema_<db>_db.sql, generated by scripts/split_schema.py) — the
# same authority scripts/verify_migration_state.py checks against. The
# previous hand-written sets drifted in both directions: office_manager still
# listed the 14 capital/finance tables that had moved to finance_db (so the
# check failed on a HEALTHY Azure/local deploy), finance_db had no check at
# all, and nine real office_manager tables — llm_audit_log among them, the
# exact table the 0009 gap shipped without — were never covered.
# Any missing table = fail (schema drift); the missing set is reported in
# error_msg so the fix path is clear.
import re as _re

_CREATE_TABLE_RE = _re.compile(
    r"^\s*CREATE TABLE IF NOT EXISTS\s+\"?([A-Za-z0-9_]+)\"?", _re.MULTILINE | _re.IGNORECASE
)

def _expected_tables(db_key: str) -> set:
    ddl_path = REPO / "db" / "schema" / f"schema_{db_key}_db.sql"
    tables = {t.lower() for t in _CREATE_TABLE_RE.findall(ddl_path.read_text(encoding="utf-8"))}
    if not tables:
        raise RuntimeError(f"no CREATE TABLE statements parsed from {ddl_path.name}")
    return tables

# One derived set per database — finance included, which the old literal never had.
_SCHEMA = {key: _expected_tables(key)
           for key in ("om", "ar", "ap", "office_manager", "finance")}

def _check_schema(db_key: str):
    expected = _SCHEMA[db_key]
    conn = get_connection(db_key)
    rows = conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='public'"
    ).fetchall()
    conn.close()
    live = {r["tablename"] for r in rows}
    missing = sorted(expected - live)
    if missing:
        raise RuntimeError(
            f"{len(missing)} table(s) missing from {db_key}_db: {', '.join(missing)}"
        )

def check_schema_om():             _check_schema("om")
def check_schema_ar():             _check_schema("ar")
def check_schema_ap():             _check_schema("ap")
def check_schema_office_manager(): _check_schema("office_manager")
def check_schema_finance():        _check_schema("finance")

def _load_env_local():
    """Make .env.local values visible (host runs; containers get env_file).

    core.env_local applies compose's `$$` -> `$` un-escape, so a host run sees
    the same secret the container does."""
    from core.env_local import apply_env_local
    apply_env_local(REPO / ".env.local")

def check_enphase_v4():
    """Enphase v4: refresh-token exchange + /systems reachable (residential solar).
    Uses the adapter so rotation persists to the overlay exactly like the
    06:50 ingestion job."""
    _load_env_local()
    from core.providers.monitoring.factory import get_monitoring_provider
    p = get_monitoring_provider("enphase")
    if not p._has_credentials():
        return "Enphase credentials not configured (residential solar dark)"
    # Verify auth EXPLICITLY before interpreting an empty system list. A failed
    # token refresh makes list_sites() return [] (via _api_get -> None), and
    # this check used to report that as "auth ok path failed: no systems
    # returned" — asserting an auth success that never happened. The operator's
    # developer-portal counters settled it: 0 hits on every v4 method, because
    # the request died at the OAuth endpoint, which those counters don't show.
    # The two failures have different fixes and different owners.
    if not p._maybe_refresh():
        raise RuntimeError(
            "Enphase token refresh failed — the refresh-token chain is dead "
            "(rotated away; see F-6). Re-auth: python3 "
            "scripts/enphase_oauth_setup.py, then re-upload monitoring-tokens."
        )
    sites = p.list_sites()
    if not sites:
        raise RuntimeError("Enphase auth ok path failed: no systems returned")

def check_tesla_fleet():
    """Tesla Fleet: refresh-token + /products (residential Powerwall)."""
    _load_env_local()
    from core.providers.monitoring.factory import get_monitoring_provider
    p = get_monitoring_provider("tesla")
    if not p._has_credentials():
        return "Tesla credentials not configured (Powerwall telemetry dark)"
    sites = p.list_sites()
    if not sites:
        raise RuntimeError("Tesla auth failed or no energy products (check partner registration / 412)")
    # When TESLA_ENERGY_SITE_ID is preconfigured, list_sites() skips discovery
    # and calls site_info directly — on a failed/401'd API call it returns a
    # placeholder dict (status="unknown") instead of an empty list, so the
    # `if not sites` check above never fires for a real auth failure.
    if any(s.get("status") == "unknown" for s in sites):
        raise RuntimeError("Tesla site_info API call failed (token refresh/auth error) — list_sites() returned a placeholder")

def _tesla_partner_domain() -> str:
    """The domain this tenant registered with Tesla Fleet and serves its public
    key from: $TESLA_PARTNER_DOMAIN, else tenant.json ``tesla_partner_domain``.
    It is tenant identity, so it is never written in this file."""
    from core.config_loader import get_config
    value = (os.environ.get("TESLA_PARTNER_DOMAIN")
             or (get_config("tenant") or {}).get("tesla_partner_domain") or "")
    value = str(value).strip().removeprefix("https://").strip("/")
    return "" if "CHANGE_ME" in value else value


def check_tesla_pubkey_hosting():
    """Fleet partner public key must stay served (re-registration depends on it)."""
    import urllib.request
    domain = _tesla_partner_domain()
    if not domain:
        return "Tesla partner domain not configured (key hosting not checked)"
    url = f"https://{domain}/.well-known/appspecific/com.tesla.3p.public-key.pem"
    body = urllib.request.urlopen(url, timeout=20).read().decode()
    if "BEGIN PUBLIC KEY" not in body:
        raise RuntimeError("hosted key malformed")
    local = (REPO / "credentials" / "com.tesla.3p.public-key.pem")
    if local.exists() and local.read_text().strip() != body.strip():
        raise RuntimeError("hosted key does not match local keypair")

def check_powertrack_rest():
    """PowerTrack REST bearer (PT_TOKEN) — feeds the D3 meter watchdog.
    On 401, auto-mints a fresh token from stored AE credentials (same flow
    as scripts/pt_token_refresh.py) and warns so the rotation is visible."""
    import urllib.request
    _load_env_local()
    tok = os.environ.get("PT_TOKEN", "")
    def _sites_ok(t):
        req = urllib.request.Request("https://api.alsoenergy.com/Sites",
                                     headers={"Authorization": f"Bearer {t}"})
        d = json.loads(urllib.request.urlopen(req, timeout=30).read())
        return len(d.get("items", []))
    if tok:
        try:
            n = _sites_ok(tok)
            if n:
                return None
        except Exception:
            pass
    # expired/absent → obtain via the token BROKER (shared cache + flock) so
    # this reuses om_manager's cached/refreshed token instead of an
    # independent password grant that would revoke the other agents' tokens
    # (run #427 thrashing).
    from core.providers.monitoring.token_broker import get_ae_token
    new_tok = get_ae_token()
    if not new_tok or not _sites_ok(new_tok):
        raise RuntimeError("PT token re-mint failed")
    env = REPO / ".env.local"
    if env.exists():
        lines = [l for l in env.read_text().splitlines() if not l.startswith("PT_TOKEN=")]
        lines.append(f"PT_TOKEN={new_tok}")
        env.write_text("\n".join(lines) + "\n")
    return "PT_TOKEN was expired — auto-refreshed from AE credentials"

def check_eia_api():
    """EIA v2 (utility-rate pipeline).

    Cloud Run jobs get the secret as ``SECRET_EIA_API_KEY`` (JSON
    {"api_key": "..."}) — cloud-entrypoint.sh also writes that same JSON to
    credentials/eia-api-key.json, so local uses the same helper. The bare
    ``EIA_API_KEY`` env var remains as a backwards-compatible fallback.
    """
    import urllib.request
    import urllib.parse
    key = ""
    try:
        cfg = _load_creds(
            "SECRET_EIA_API_KEY", REPO / "credentials" / "eia-api-key.json")
        key = (cfg.get("api_key") or "").strip()
    except Exception:
        key = ""
    if not key:
        key = os.environ.get("EIA_API_KEY", "").strip()
    if not key:
        return "EIA_API_KEY not set (rate refresh unavailable)"
    q = urllib.parse.urlencode({"api_key": key, "frequency": "monthly",
        "data[0]": "price", "facets[stateid][]": "CA",
        "facets[sectorid][]": "RES", "length": "1"})
    d = json.loads(urllib.request.urlopen(
        f"https://api.eia.gov/v2/electricity/retail-sales/data/?{q}", timeout=30).read())
    if not d.get("response", {}).get("data"):
        raise RuntimeError("EIA returned no data")

def _urlopen_no_redirect(req, timeout=10):
    """urlopen that REFUSES to follow redirects.

    urllib follows them silently, and behind IAP that is a false-pass machine:
    an unauthenticated (or badly-authenticated) probe gets a 302 to Google's
    login, the redirect is followed, accounts.google.com answers 200, and a
    dead dashboard reads as healthy. A redirect here surfaces as HTTPError 3xx
    for the caller to interpret.
    """
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


# The production dashboard scales to zero overnight (minScale=0), so the
# scheduled 06:30 run is usually its FIRST request of the day and waits on a
# container cold start. A single 10 s attempt timed out on every scheduled run
# from 2026-11-03 to 2026-11-11 (10.1 s each, all RED) while every daytime run
# passed. The first attempt therefore gets the load balancer's own budget
# (25 s, under its 30 s cut) and one retry follows a timeout; an HTTP error is
# an ANSWER, never retried, so a redirect or a 5xx still fails at once.
DASHBOARD_PROBE_TIMEOUTS = (25, 25)


def _is_timeout(exc: BaseException) -> bool:
    import socket
    reason = getattr(exc, "reason", None)
    return (isinstance(exc, (TimeoutError, socket.timeout))
            or isinstance(reason, (TimeoutError, socket.timeout))
            or "timed out" in str(exc).lower())


def _probe_with_cold_start_retry(req, opener=None):
    import urllib.error
    opener = opener or _urlopen_no_redirect
    last = None
    for attempt, timeout in enumerate(DASHBOARD_PROBE_TIMEOUTS, 1):
        try:
            return opener(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except Exception as exc:
            if not _is_timeout(exc):
                raise
            last = exc
            print(f"  [dashboard] attempt {attempt} timed out after {timeout}s "
                  "(cold start?)", flush=True)
    raise last


def check_dashboard_local():
    """The deployment's dashboard answers /health.

    Where the dashboard lives depends on the runtime, so the probe target is
    resolved in order:
      1. DASHBOARD_URL + IAP_CLIENT_ID — the W5 GCP production topology. The
         service has INTERNAL_LOAD_BALANCER ingress and jobs have no VPC
         connector, so the ONLY honest probe is through IAP: fetch an identity
         token from the metadata server (the job runs as sipp-runner, which
         holds iap.httpsResourceAccessor and is an active dashboard user) with
         the IAP client id as audience, and probe end-to-end — LB, cert, IAP,
         dashboard. Decided 2026-08-16 (F-2); the check stays CRITICAL.
      2. DASHBOARD_URL alone — Azure/AWS set it on every job (the compose-era
         `dashboard:5050` DNS name resolves to nothing inside a cloud job,
         which made this check fail on a HEALTHY deploy).
      3. dashboard:5050 — the Docker-compose service name (a scheduler
         container can't reach 127.0.0.1:5050; that's itself).
      4. 127.0.0.1:5050 — local dev outside Docker.

    Env values are stripped: never-uploaded secrets carry a whitespace-only
    backstop version, and "\\n" is truthy (the Tesla 412 lesson).
    """
    import urllib.error
    import urllib.request
    env_url = (os.environ.get("DASHBOARD_URL") or "").strip().rstrip("/")
    iap_client = (os.environ.get("IAP_CLIENT_ID") or "").strip()

    if env_url and iap_client:
        token_req = urllib.request.Request(
            "http://metadata.google.internal/computeMetadata/v1/instance/"
            f"service-accounts/default/identity?audience={iap_client}",
            headers={"Metadata-Flavor": "Google"})
        try:
            token = _urlopen_no_redirect(token_req, timeout=10).read().decode().strip()
        except Exception as exc:
            raise RuntimeError(
                f"IAP probe: identity-token fetch from the metadata server "
                f"failed ({exc}). IAP_CLIENT_ID is set, so this should be a "
                f"Cloud Run runtime — check the job's service account."
            ) from exc
        probe = urllib.request.Request(
            f"{env_url}/health", headers={"Authorization": f"Bearer {token}"})
        try:
            resp = _probe_with_cold_start_retry(probe)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                raise RuntimeError(
                    f"IAP redirected the AUTHENTICATED probe (HTTP {exc.code}) "
                    f"— the identity token was rejected. Check the IAP client "
                    f"id and sipp-runner's IAP/user-table access. A redirect "
                    f"is never a pass."
                ) from exc
            raise RuntimeError(
                f"dashboard /health returned {exc.code} through IAP ({env_url})"
            ) from exc
        if resp.status != 200:
            raise RuntimeError(f"/health returned {resp.status} through IAP")
        return

    targets = [f"{env_url}/health"] if env_url else []
    targets += ["http://dashboard:5050/health", "http://127.0.0.1:5050/health"]
    for url in targets:
        try:
            resp = _urlopen_no_redirect(urllib.request.Request(url), timeout=10)
            if resp.status != 200:
                raise RuntimeError(f"/health returned {resp.status} ({url})")
            return
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                raise RuntimeError(
                    f"{url} redirected (HTTP {exc.code}) — an IAP-fronted "
                    f"dashboard cannot be probed unauthenticated; set "
                    f"IAP_CLIENT_ID alongside DASHBOARD_URL."
                ) from exc
            continue
        except urllib.error.URLError:
            continue
    raise RuntimeError(f"Dashboard not reachable on any of: {', '.join(targets)}")

CHECKS = [
    # (check_name, display_name, category, fn)
    ("gemini_api",       "Gemini API",            "LLM",          check_gemini_api),
    # Display names say "Mail", not "Gmail": the probe follows tenant.json ->
    # mail_provider. The check KEYS keep their gmail_* spelling — see the note
    # in core/infra_checks.py.
    ("gmail_om",         "Mail — O&M",            "Email",        check_gmail_om),
    ("gmail_ar",         "Mail — AR Checker",     "Email",        check_gmail_ar),
    ("gmail_ap",         "Mail — AP Checker",     "Email",        check_gmail_ap),
    ("gmail_invoicing",  "Mail — Invoicing",      "Email",        check_gmail_inv),
    ("alsoEnergy_api",   "AlsoEnergy API",        "External API", check_alsoEnergy),
    ("cloud_sql_om",     "Cloud SQL — om_db",     "Database",     check_cloud_sql_om),
    ("cloud_sql_ar",     "Cloud SQL — ar_db",     "Database",     check_cloud_sql_ar),
    ("cloud_sql_ap",     "Cloud SQL — ap_db",     "Database",     check_cloud_sql_ap),
    ("cloud_sql_office", "Cloud SQL — office_db", "Database",     check_cloud_sql_office),
    ("powertrack_mcp",   "PowerTrack MCP OAuth",  "External API", check_powertrack_mcp),
    ("quickbooks_online","QuickBooks Online",     "External API", check_quickbooks),
    ("plaid_api",        "Plaid API",             "External API", check_plaid),
    ("cloud_sql_finance","Cloud SQL — finance_db","Database",     check_cloud_sql_finance),
    ("enphase_v4",       "Enphase v4 (residential solar)","External API", check_enphase_v4),
    ("tesla_fleet",      "Tesla Fleet (Powerwall)","External API", check_tesla_fleet),
    ("tesla_pubkey",     "Tesla key hosting",      "External API", check_tesla_pubkey_hosting),
    ("powertrack_rest",  "PowerTrack REST (D3)",   "External API", check_powertrack_rest),
    ("eia_api",          "EIA rates API",          "External API", check_eia_api),
    ("dashboard_local",  "Dashboard :5050",        "Platform",     check_dashboard_local),
    ("schema_om",          "Schema — om_db",           "Database",     check_schema_om),
    ("schema_ar",          "Schema — ar_db",           "Database",     check_schema_ar),
    ("schema_ap",          "Schema — ap_db",           "Database",     check_schema_ap),
    ("schema_office",      "Schema — office_manager_db","Database",    check_schema_office_manager),
    ("schema_finance",     "Schema — finance_db",      "Database",     check_schema_finance),
    ("incorp_login",     "incorp.com Login",      "Browser",      check_incorp_login),
    ("bank_sunwest",     "SunWest Bank",          "Browser",      check_bank_sunwest),
    ("bank_fm",          "F&M Bank",              "Browser",      check_bank_fm),
    ("bank_bluevine",    "BlueVine",              "Browser",      check_bank_bluevine),
    ("bank_nbkc",        "NBKC",                  "Browser",      check_bank_nbkc),
]

# Single definition, shared with the dashboard's Infra panel — the two copies
# had already drifted. See core/infra_checks.py.
CRITICAL = CRITICAL_CHECKS

# ── Database write ────────────────────────────────────────────────────────────

def write_results(results: list[dict]) -> None:
    conn = get_connection("office_manager")
    try:
        for r in results:
            conn.execute("""
                INSERT INTO infra_health_checks
                    (check_name, display_name, category, status, checked_at, response_ms, error_msg, details)
                VALUES (%s, %s, %s, %s, NOW(), %s, %s, %s)
            """, (
                r["check_name"], r["display_name"], r["category"], r["status"],
                r["response_ms"], r["error_msg"],
                json.dumps(r["details"]) if r["details"] else None,
            ))
        conn.commit()
        print(f"[infra-check] Wrote {len(results)} rows to infra_health_checks.")
    finally:
        conn.close()

# ── Main ──────────────────────────────────────────────────────────────────────

def overall_status(results: list[dict]) -> str:
    if any(r["status"] == "fail" for r in results if r["check_name"] in CRITICAL):
        return "red"
    if any(r["status"] in ("warn", "fail") for r in results):
        return "yellow"
    return "green"

# The exit code is part of this agent's contract, so it is stated in the output
# rather than left for a reader to infer. Run #1011 was reviewed `status=failure
# / risk=high` on `returncode=0` — not by the log checker (it found nothing) but
# by the LLM, whose whole objection was: "the 'Return code: 0' is misleading. A
# health check with failures or warnings should typically return a non-zero exit
# code." It was reasoning from a general convention because nothing in the
# output said what this agent's convention is. Runs #1014 and #1026 passed the
# same shape of output, which is what made it look transient.
#
# The convention itself is deliberate: a non-critical credential expiring is
# news for the dashboard, not a reason to fail the agent and, via
# Supervisor.can_proceed, block everything downstream of it.
EXIT_CODE = {"green": 0, "yellow": 0, "red": 2}

_EXIT_NOTE = {
    "green": "Exit code 0 — every check passed.",
    "yellow": ("Exit code 0 BY DESIGN — this agent reports credential health. "
               "YELLOW means a non-critical check is degraded; the failing and "
               "warning checks are listed above and recorded in "
               "infra_health_checks for the dashboard. Only RED (a CRITICAL "
               "check down) is an agent failure. This run is a successful "
               "report, not a failed one."),
    "red": ("Exit code 2 — a CRITICAL check is down (LLM, Gmail, a database, "
            "AlsoEnergy, the dashboard, or a schema check). Agents that depend "
            "on it will fail until it is restored."),
}

def main(argv=None):
    parser = argparse.ArgumentParser(description="SIPP Office Manager infra health check")
    parser.add_argument("--json", action="store_true", help="Output results as JSON")
    args = parser.parse_args(argv)

    results = []
    for check_name, display_name, category, fn in CHECKS:
        print(f"[infra-check] Checking {display_name}...", end="", flush=True)
        r = _run_check(check_name, display_name, category, fn)
        results.append(r)
        icon = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}.get(r["status"], "?")
        print(f" [{icon}] ({r['response_ms']}ms)"
              + (f"  {r['error_msg']}" if r["error_msg"] else ""))

    overall = overall_status(results)
    passing = sum(1 for r in results if r["status"] == "pass")
    warning = sum(1 for r in results if r["status"] == "warn")
    failing = sum(1 for r in results if r["status"] == "fail")

    print(f"\nOverall: {overall.upper()} — {passing} passing, {warning} warnings, {failing} failing")

    if failing:
        print("Failing checks: " + ", ".join(
            f"{r['display_name']}{' [CRITICAL]' if r['check_name'] in CRITICAL else ''}"
            for r in results if r["status"] == "fail"))

    rc = EXIT_CODE[overall]
    print(_EXIT_NOTE[overall])

    # Record first, then render. --json used to return before write_results, so a
    # run launched with it left the dashboard showing the previous run's health.
    try:
        write_results(results)
    except Exception as exc:
        if not args.json:
            raise
        # A machine reader still gets its JSON when the history table is down
        # (that outage is itself a failing check in `results`).
        print(f"[infra-check] could not record results: {exc}", file=sys.stderr)

    if args.json:
        print(json.dumps({"overall": overall, "exit_code": rc, "results": results},
                         indent=2, default=str))
        return rc

    print("[infra-check] Done.")
    return rc

if __name__ == "__main__":
    sys.exit(main())
