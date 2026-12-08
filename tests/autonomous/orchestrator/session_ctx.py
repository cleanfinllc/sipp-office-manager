"""Session context — IAP token minting, expiry watch, and browser context refresh.

Resolves the dashboard URL, mints IAP identity tokens, and monitors expiry
so the orchestrator can refresh mid-session (B9).
"""

from __future__ import annotations

import base64
import json
import structlog
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = structlog.get_logger(__name__)

ROOT = Path(__file__).resolve().parents[3]


def _token_expiry(token: str) -> Optional[datetime]:
    """Return the expiry datetime of a JWT, or None."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        if exp:
            return datetime.fromtimestamp(int(exp), tz=timezone.utc)
    except Exception:
        pass
    return None


def mint_token(stack: str) -> tuple[str, str]:
    """Mint an IAP identity token. Returns (token, expiry_iso).

    Delegates to tests/cloud_auth.py which handles ADC fallback.
    """
    import sys
    sys.path.insert(0, str(ROOT))
    from tests.cloud_auth import identity_token

    token = identity_token()
    expiry = _token_expiry(token)
    expiry_iso = expiry.isoformat() if expiry else ""
    return token, expiry_iso


def resolve_dashboard_url(stack: str) -> str:
    """Resolve the dashboard URL for the given Pulumi stack."""
    import sys
    sys.path.insert(0, str(ROOT))
    from tests.cloud_auth import dashboard_url
    return dashboard_url()


def needs_refresh(token: str, threshold_seconds: int = 300) -> bool:
    """True if the token expires within ``threshold_seconds``."""
    expiry = _token_expiry(token)
    if expiry is None:
        return True
    remaining = (expiry - datetime.now(timezone.utc)).total_seconds()
    return remaining < threshold_seconds