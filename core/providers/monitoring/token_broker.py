"""AlsoEnergy token broker — the ONE way to obtain an AE bearer token.

AlsoEnergy **revokes prior tokens on a new password login**, so every
independent password grant against the AE auth endpoint invalidates every
other consumer's cached token (the run #427 thrashing; ``core/ae_analyst.py``'s
inline grant used to revoke the O&M parser's token on every AE Live query).
The fix is structural: this broker is the only code allowed to trigger AE
auth, and ``tests/unit/test_token_broker.py`` greps the repo to keep it that
way — the auth endpoint path literal may appear only in the AE client.

What it adds over ``ae_lib.get_token_sync`` (which it delegates to — that
function already does cache → refresh → password-grant with a 401-validated
probe, against the shared cache ``credentials/ae_token_cache.json``):

- **Credential loading** in one place: env ``AE_USERNAME``/``AE_PASSWORD``
  first, else ``credentials/ae-credentials.json`` — the same precedence the
  consumers each reimplemented.
- **Cross-process single-flight** via ``flock`` on a lockfile next to the
  cache. The cache file itself had no locking, so two processes could both
  decide to password-grant and revoke each other. ``credentials/`` is
  bind-mounted rw into both the scheduler and dashboard containers
  (docker-compose.yml), so the lock serializes host + both containers.
  **Scope: the local deploy profile.** Cloud Run instances share no
  filesystem; the revoke-on-login race survives there (documented gap — a
  shared-store broker is future work).
- **Running-loop safety**: ``get_token_sync`` calls ``asyncio.run``, which
  raises on a thread that already has a running loop; the broker detects
  that and runs the call in a worker thread.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import fcntl
import json
import os
import sys
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AE_CREDS_FILE = _REPO_ROOT / "credentials" / "ae-credentials.json"
_LOCK_FILE = _REPO_ROOT / "credentials" / "ae_token_cache.lock"


def _ae_lib():
    """Import the AE client (kept as a function so tests can monkeypatch
    ``sys.modules['ae_lib']``; the shim at modules/om-manager/lib/ae_lib.py
    aliases to the same module object)."""
    if "ae_lib" in sys.modules:          # test seam / legacy alias
        return sys.modules["ae_lib"]
    from core.providers.monitoring import alsoenergy_client
    return alsoenergy_client


def load_ae_credentials() -> tuple[str, str]:
    """AE username/password: env ``AE_USERNAME``/``AE_PASSWORD``, else
    ``credentials/ae-credentials.json``. Raises RuntimeError if absent —
    a missing credential must be a named failure, not an empty login."""
    user = os.environ.get("AE_USERNAME", "")
    pwd = os.environ.get("AE_PASSWORD", "")
    if user and pwd:
        return user, pwd
    try:
        creds = json.loads(_AE_CREDS_FILE.read_text())
        return creds["username"], creds["password"]
    except FileNotFoundError:
        raise RuntimeError(
            "No AlsoEnergy credentials: set AE_USERNAME/AE_PASSWORD or "
            f"provide {_AE_CREDS_FILE}"
        ) from None
    except (KeyError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Malformed {_AE_CREDS_FILE}: {exc}") from exc


def _locked_get_token(username: str, password: str, token: Optional[str]) -> str:
    """Hold the flock across the whole validate-or-grant sequence, so two
    processes can never both decide the cache is stale and both grant."""
    ae = _ae_lib()
    _LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(_LOCK_FILE, "w") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            return ae.get_token_sync(username, password, token=token)
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)


def get_ae_token(token: Optional[str] = None) -> str:
    """Return a live-validated AlsoEnergy access token from the shared cache.

    The token doubles as the PowerTrack REST bearer (same api.alsoenergy.com
    host). Safe to call from plain sync code or from a thread that already
    has a running event loop.
    """
    username, password = load_ae_credentials()
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _locked_get_token(username, password, token)
    # A loop is running on this thread; get_token_sync's asyncio.run would
    # raise. Run the blocking call on a worker thread instead.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_locked_get_token, username, password, token).result()
