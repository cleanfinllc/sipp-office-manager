"""
OAuth helpers for MCP servers that use OAuth 2.1 + dynamic client registration
(e.g. AlsoEnergy PowerTrack MCP at https://powertrack-mcp.stem.com/).

Provides:
- `FileTokenStorage` — JSON-file token persistence under credentials/
- `build_oauth_provider(server_url, server_key)` — returns an httpx.Auth-compatible
  OAuth provider that the langchain-mcp-adapters MultiServerMCPClient accepts
  via the per-server `auth` key.

The provider drives the browser-based authorization flow on first use:
opens the user's default browser to the authorization URL and runs a tiny
local HTTP server on 127.0.0.1:8765 to capture the redirect with the code.
Subsequent runs reuse the stored access/refresh tokens.
"""

from __future__ import annotations

import asyncio
import json
import structlog
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlparse
from core.browser import open_url
from core.cloud_runtime import on_cloud

logger = structlog.get_logger(__name__)

_ROOT = Path(__file__).resolve().parents[1]
_CREDS_DIR = _ROOT / "credentials"
_CREDS_DIR.mkdir(exist_ok=True)

REDIRECT_HOST = "127.0.0.1"
REDIRECT_PORT = 8765
REDIRECT_URI = f"http://{REDIRECT_HOST}:{REDIRECT_PORT}/callback"

CLIENT_NAME = "SIPP Office Manager"
CLIENT_URI = "https://github.com/contosollc/sipp-office-manager"

def token_secret_name(server_key: str) -> str:
    """Platform-secret name holding an MCP server's token blob.

    Must match deploy.py's _SECRET_FILE_MAP entry for
    ``credentials/mcp_<server_key>_tokens.json`` — the two writers of this blob
    (this module's FileTokenStorage and mcp_token_manager's silent refresh)
    derive it from here so they cannot drift onto different secrets.
    """
    return f"mcp-{server_key}-tokens"


# ── Token storage (JSON file per MCP server) ──────────────────────────────────

class FileTokenStorage:
    """Persist MCP OAuth tokens + dynamically-registered client info to a JSON
    file under credentials/.  Implements the mcp.client.auth.TokenStorage
    protocol.
    """

    def __init__(self, server_key: str):
        self.path = _CREDS_DIR / f"mcp_{server_key}_tokens.json"
        self._server_key = server_key

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("Could not parse %s: %s", self.path, e)
            return {}

    def _save(self, blob: dict) -> None:
        payload = json.dumps(blob, indent=2, default=str)
        self.path.write_text(payload, encoding="utf-8")
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        # On a cloud runtime the filesystem is ephemeral — write back to the
        # platform secret so a refreshed token survives the container. The gate
        # is core/cloud_runtime.py, NOT a private list: this one omitted
        # CLOUD_RUN_JOB, so every rotation inside a Cloud Run *job* was dropped
        # (PowerTrack, 2026-08-22) exactly as the Enphase chain was.
        if on_cloud():
            _write_token_to_secret_manager(
                token_secret_name(self._server_key),
                payload.encode("utf-8"),
            )

    # ── TokenStorage protocol ────────────────────────────────────────────────

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken
        blob = self._load()
        tok = blob.get("tokens")
        if not tok:
            return None
        try:
            return OAuthToken(**tok)
        except Exception as e:
            logger.warning("Could not parse stored tokens: %s", e)
            return None

    async def set_tokens(self, tokens) -> None:
        blob = self._load()
        try:
            blob["tokens"] = tokens.model_dump()
        except Exception:
            blob["tokens"] = dict(tokens.__dict__)
        self._save(blob)

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull
        blob = self._load()
        info = blob.get("client_info")
        if not info:
            return None
        try:
            return OAuthClientInformationFull(**info)
        except Exception as e:
            logger.warning("Could not parse stored client_info: %s", e)
            return None

    async def set_client_info(self, client_info) -> None:
        blob = self._load()
        try:
            blob["client_info"] = client_info.model_dump()
        except Exception:
            blob["client_info"] = dict(client_info.__dict__)
        self._save(blob)

# ── Secret Manager write-back (Cloud Run only) ────────────────────────────────

def _write_token_to_secret_manager(secret_name: str, payload: bytes) -> None:
    """Persist token blob to Secret Manager. Fire-and-forget: logs on failure, never raises."""
    project = os.environ.get("PROJECT_ID") or os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project and os.environ.get("AZURE_KEY_VAULT_NAME"):
        # Azure: PROJECT_ID is unset, so the old code dropped every refreshed
        # token (MCP OAuth silently stops surviving container restarts). Write
        # to Key Vault via the secrets provider instead.
        try:
            from core.providers.secrets.azure import AzureSecretsProvider
            AzureSecretsProvider().set(secret_name, payload.decode("utf-8", errors="replace"))
            logger.info("MCP token persisted to Key Vault: %s", secret_name)
        except Exception as exc:  # noqa: BLE001 — fire-and-forget
            logger.warning("Failed to persist MCP token to Key Vault (%s): %s", secret_name, exc)
        return
    if not project and (
        os.environ.get("CLOUD_PLATFORM") == "aws"
        or os.environ.get("SECRETS_BACKEND", "").lower() == "aws"
    ):
        # AWS (W12 PR 6): the W10 Azure defect, reproduced on a third cloud —
        # PROJECT_ID is unset on AWS, so without this branch every refreshed
        # PowerTrack token was silently dropped. Write to Secrets Manager.
        try:
            from core.providers.secrets.aws import AWSSecretsProvider
            AWSSecretsProvider().set(secret_name, payload.decode("utf-8", errors="replace"))
            logger.info("MCP token persisted to Secrets Manager: %s", secret_name)
        except Exception as exc:  # noqa: BLE001 — fire-and-forget
            logger.warning("Failed to persist MCP token to Secrets Manager (%s): %s", secret_name, exc)
        return
    if not project:
        logger.warning("MCP token write-back skipped: PROJECT_ID not set")
        return
    try:
        from google.cloud import secretmanager
        client = secretmanager.SecretManagerServiceClient()
        parent = f"projects/{project}/secrets/{secret_name}"
        try:
            client.add_secret_version(
                request={"parent": parent, "payload": {"data": payload}}
            )
        except Exception:
            # Secret doesn't exist yet — create it then add the version
            client.create_secret(
                request={
                    "parent": f"projects/{project}",
                    "secret_id": secret_name,
                    "secret": {"replication": {"automatic": {}}},
                }
            )
            client.add_secret_version(
                request={"parent": parent, "payload": {"data": payload}}
            )
        logger.info("MCP token persisted to Secret Manager: %s", secret_name)
    except Exception as exc:
        logger.warning("Failed to persist MCP token to Secret Manager (%s): %s", secret_name, exc)

# ── Browser redirect + local callback server ──────────────────────────────────

class _OneShotCallbackServer:
    """Tiny HTTP server that listens once for /callback?code=...&state=...
    and returns the (code, state) tuple.  Runs on 127.0.0.1:8765 by default.
    """

    def __init__(self, host: str = REDIRECT_HOST, port: int = REDIRECT_PORT):
        self.host = host
        self.port = port
        self._result: tuple[str | None, str | None] | None = None
        self._error: str | None = None
        self._server: HTTPServer | None = None

    def _handler_factory(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args, **_kwargs):  # silence stderr
                return

            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = parse_qs(parsed.query or "")
                code = (qs.get("code") or [None])[0]
                state = (qs.get("state") or [None])[0]
                err = (qs.get("error") or [None])[0]
                if err:
                    outer._error = err
                outer._result = (code, state)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                body = (
                    "<html><body style='font-family:system-ui;padding:32px'>"
                    "<h2>SIPP Office Manager — PowerTrack MCP</h2>"
                    f"<p>{'Auth complete. You can close this tab.' if code else 'Auth failed: ' + (err or 'no code')}</p>"
                    "</body></html>"
                )
                self.wfile.write(body.encode("utf-8"))

        return Handler

    def start(self):
        self._server = HTTPServer((self.host, self.port), self._handler_factory())
        thread = Thread(target=self._server.serve_forever, daemon=True)
        thread.start()
        return thread

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    async def wait_for_code(self, timeout_seconds: float = 300.0) -> tuple[str, str | None]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while self._result is None:
            if loop.time() > deadline:
                raise TimeoutError("OAuth callback did not arrive within timeout")
            await asyncio.sleep(0.2)
        code, state = self._result
        if not code:
            raise RuntimeError(f"OAuth callback returned no code (error={self._error or '?'})")
        return code, state

# ── OAuth provider factory ────────────────────────────────────────────────────

def build_oauth_provider(server_url: str, server_key: str):
    """Build an OAuthClientProvider for the given MCP server.

    The provider can be passed as the `auth` value in a
    langchain-mcp-adapters StreamableHttpConnection dict.

    First use of an authenticated tool will trigger a browser popup; the user
    completes consent in the AlsoEnergy/Stem login page and is redirected to
    http://127.0.0.1:8765/callback. Tokens are then persisted to
    credentials/mcp_<server_key>_tokens.json. Refresh is handled automatically
    on subsequent calls.
    """
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientMetadata

    storage = FileTokenStorage(server_key)

    metadata = OAuthClientMetadata(
        client_name=CLIENT_NAME,
        redirect_uris=[REDIRECT_URI],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",  # public client
        client_uri=CLIENT_URI,
    )

    callback_server = _OneShotCallbackServer()

    async def redirect_handler(auth_url: str) -> None:
        callback_server.start()
        print(f"\nOpening browser for PowerTrack MCP authorization:\n  {auth_url}\n")
        try:
            open_url(auth_url)
        except Exception:
            pass  # if webbrowser fails, user can paste manually
        print(f"Waiting for redirect to {REDIRECT_URI} ...")

    async def callback_handler() -> tuple[str, str | None]:
        try:
            code, state = await callback_server.wait_for_code()
            return code, state
        finally:
            callback_server.stop()

    return OAuthClientProvider(
        server_url=server_url,
        client_metadata=metadata,
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )
