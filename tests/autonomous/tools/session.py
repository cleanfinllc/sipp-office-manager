#!/usr/bin/env python3
"""session.py — open one autonomous test session.

Resolves the dashboard URL, mints an IAP identity token via tests/cloud_auth.py,
renders tests/autonomous/mcp/playwright.config.json (gitignored) from the
tracked template with the Authorization header injected, prints the session_id
that namespaces artifacts, and preflights GET /health.

> Tokens last ~1 hour and the Playwright MCP server reads the config at start.
> A session longer than that needs ``--refresh`` AND an MCP server restart —
> a mid-session IAP 403 means exactly this. Documented loudly in the README.
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tests.cloud_auth import dashboard_url, identity_token  # noqa: E402

MCP_DIR = ROOT / "tests" / "autonomous" / "mcp"
TEMPLATE = MCP_DIR / "playwright.config.template.json"
RENDERED = MCP_DIR / "playwright.config.json"  # gitignored — holds a live credential
ARTIFACTS = ROOT / "tests" / "autonomous" / "artifacts"


def token_expiry(token: str) -> str:
    """RFC3339 expiry of a JWT (base64url payload, ``exp`` claim). Unknown → ''."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        if exp:
            return datetime.fromtimestamp(int(exp), tz=timezone.utc).isoformat()
    except Exception:
        pass
    return ""


def render_config(token: str, dest: Path = RENDERED) -> Path:
    """Render the tracked template into the gitignored config with the token."""
    rendered = TEMPLATE.read_text(encoding="utf-8").replace("__IAP_TOKEN__", token)
    dest.write_text(rendered, encoding="utf-8")
    return dest


def open_session(stack: str, refresh: bool, health_timeout: int) -> dict:
    """Mint the token, render the config, preflight /health. Returns facts dict."""
    url = dashboard_url()
    token = identity_token()
    dest = render_config(token)
    (ARTIFACTS / "sessions").mkdir(parents=True, exist_ok=True)
    session_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    expiry = token_expiry(token)

    r = requests.get(
        f"{url}/health",
        headers={"Authorization": f"Bearer {token}"},
        timeout=health_timeout,
    )
    health = {}
    if r.status_code == 200:
        try:
            health = r.json()
        except Exception:
            pass
    if health.get("status") != "ok":
        raise RuntimeError(
            f"/health preflight failed: HTTP {r.status_code} {r.text[:300]}"
        )
    return {
        "session_id": session_id,
        "url": url,
        "token_expiry": expiry,
        "config": str(dest),
        "health": health,
        "stack": stack,
        "refresh": refresh,
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--refresh", action="store_true",
                   help="re-mint the IAP token and rewrite the rendered config")
    p.add_argument("--stack", default=None, help="pulumi stack for IAP audience (default: PULUMI_STACK, else tenant.json tenant_id)")
    p.add_argument("--health-timeout", type=int, default=30)
    args = p.parse_args()
    if getattr(args, "stack", "") is None:
        from tests.target import default_stack
        args.stack = default_stack()

    facts = open_session(args.stack, args.refresh, args.health_timeout)
    print(f"session_id     : {facts['session_id']}")
    print(f"dashboard url  : {facts['url']}")
    print(f"token expiry   : {facts['token_expiry']}  (≈1h — refresh + MCP restart past this)")
    print(f"rendered config: {facts['config']}")
    print(f"/health        : status={facts['health'].get('status')!r} "
          f"build={facts['health'].get('build', {}).get('image_git_sha', 'n/a')}"
          f"{'/dirty' if facts['health'].get('build', {}).get('image_git_dirty') == 'true' else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
