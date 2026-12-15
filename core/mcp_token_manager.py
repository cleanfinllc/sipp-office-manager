"""
MCP Token Manager — auto-refresh for PowerTrack Bearer tokens.

Decodes the JWT exp claim without signature verification to check expiry,
then calls the /token refresh endpoint if the token is within the refresh
window (5 minutes before expiry). Updates both the credentials file and
the process environment so subsequent calls get the fresh token.

Usage (called automatically by ae_analyst._build_client_config):
    token = get_valid_pt_token("powertrack", server_block)
"""
from __future__ import annotations

import base64
import json
import structlog
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from core.cloud_runtime import on_cloud

logger = structlog.get_logger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CREDS_DIR = _REPO_ROOT / "credentials"
_REFRESH_BUFFER_SECS = 300  # refresh 5 minutes before expiry

def _decode_jwt_exp(token: str) -> Optional[float]:
    """Extract exp claim from a JWT without signature verification."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        # Pad base64 as needed
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        return float(payload.get("exp", 0)) or None
    except Exception:
        return None

def _is_expired(token: str) -> bool:
    """Return True if the token is expired or expires within the buffer window."""
    exp = _decode_jwt_exp(token)
    if exp is None:
        # No exp claim — assume expired to force a refresh attempt
        return True
    return time.time() >= (exp - _REFRESH_BUFFER_SECS)

def _token_file_path(server_key: str) -> Path:
    return _CREDS_DIR / f"mcp_{server_key}_tokens.json"

def _load_token_blob(server_key: str) -> dict:
    path = _token_file_path(server_key)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

def _save_token_blob(server_key: str, blob: dict) -> None:
    path = _token_file_path(server_key)
    payload = json.dumps(blob, indent=2, default=str)
    try:
        path.write_text(payload, encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except Exception as exc:
        logger.warning("Could not save token blob for %s: %s", server_key, exc)
    _persist_to_cloud(server_key, payload)


def _persist_to_cloud(server_key: str, payload: str) -> None:
    """Write the rotated blob back to the platform secret. Never raises.

    This module refreshes the token on a schedule (infra_check's daily probe,
    every AE Live query) and PowerTrack's OAuth 2.1 server issues a NEW
    refresh token on each use — ``_refresh_token`` replaces the whole ``tokens``
    dict. Persisting only to the file meant a rotation inside a Cloud Run job
    died with its container, and the next execution replayed a refresh token
    the server had already consumed: "refresh token does not exist", which
    reads as a revoked credential rather than a lost write (measured
    2026-08-22, sipp-infra-check). Same defect as fetch-qbo-costs.py had.
    """
    if not on_cloud():
        return
    try:
        from core.mcp_oauth import _write_token_to_secret_manager, token_secret_name
        _write_token_to_secret_manager(token_secret_name(server_key), payload.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 — fire-and-forget, like the helper
        logger.warning(
            "Could not persist rotated %s token to its platform secret (%s). "
            "The next execution will replay the previous refresh token and may "
            "fail with invalid_grant.", server_key, exc,
        )

def _discover_token_endpoint(server_url: str) -> Optional[str]:
    """Fetch /.well-known/oauth-authorization-server to find the token endpoint."""
    base = server_url.rstrip("/")
    discovery_url = f"{base}/.well-known/oauth-authorization-server"
    try:
        req = urllib.request.Request(discovery_url, headers={"Accept": "application/json"})
        resp = urllib.request.urlopen(req, timeout=8)
        meta = json.loads(resp.read())
        return meta.get("token_endpoint")
    except Exception as exc:
        logger.debug("OAuth discovery failed for %s: %s", server_url, exc)
        return None

def _refresh_token(server_key: str, server_url: str) -> Optional[str]:
    """
    Use the stored refresh_token to obtain a new access_token.
    Returns the new access_token on success, None on failure.
    """
    blob = _load_token_blob(server_key)
    tokens = blob.get("tokens", {})
    client = blob.get("client_info", {})

    refresh_tok = tokens.get("refresh_token")
    client_id = client.get("client_id")
    client_secret = client.get("client_secret", "")

    if not refresh_tok or not client_id:
        logger.warning("No refresh_token or client_id stored for %s — cannot auto-refresh", server_key)
        return None

    token_endpoint = _discover_token_endpoint(server_url)
    if not token_endpoint:
        # Fall back to <server_url>/token
        token_endpoint = server_url.rstrip("/") + "/token"

    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_tok,
        "client_id": client_id,
        "client_secret": client_secret,
    }).encode()

    try:
        req = urllib.request.Request(
            token_endpoint,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        resp = urllib.request.urlopen(req, timeout=10)
        new_tokens = json.loads(resp.read())
        access_token = new_tokens.get("access_token")
        if not access_token:
            logger.warning("Token refresh for %s returned no access_token", server_key)
            return None

        # Persist updated tokens (preserve client_info)
        blob["tokens"] = new_tokens
        _save_token_blob(server_key, blob)
        logger.info("PowerTrack token auto-refreshed for %s", server_key)
        return access_token

    except urllib.error.HTTPError as exc:
        logger.warning("Token refresh HTTP %d for %s: %s", exc.code, server_key, exc.read()[:200])
    except Exception as exc:
        logger.warning("Token refresh failed for %s: %s", server_key, exc)
    return None

def get_valid_pt_token(server_key: str, server_url: str, env_var: str = "PT_TOKEN") -> Optional[str]:
    """
    Return a valid access token, auto-refreshing if expired.

    Priority:
      1. Env var (PT_TOKEN) — if set and not expired, use it
      2. Token file — if current token expired, refresh via refresh_token
      3. Return None if refresh fails (caller falls back to OAuth browser flow)

    Also updates the env var in the current process so the next call is fast.
    """
    # 1. Check the env var first
    env_token = os.environ.get(env_var, "")
    if env_token and not _is_expired(env_token):
        return env_token

    # 2. Check the token file for a current access token
    blob = _load_token_blob(server_key)
    file_token = blob.get("tokens", {}).get("access_token", "")
    if file_token and not _is_expired(file_token):
        os.environ[env_var] = file_token
        return file_token

    # 3. Both expired — attempt refresh
    logger.info("PT token expired — attempting silent refresh for %s", server_key)
    new_token = _refresh_token(server_key, server_url)
    if new_token:
        os.environ[env_var] = new_token
        return new_token

    logger.warning("Auto-refresh failed for %s — caller should fall back to OAuth flow", server_key)
    return None
