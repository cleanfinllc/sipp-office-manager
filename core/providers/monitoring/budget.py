"""Per-provider request budgeting for rate-limited monitoring APIs.

AlsoEnergy is effectively uncapped, which is why nothing in the original
design had a quota seam. The new platforms are not:

  * SolarEdge — 300 requests/day per site (plus 300/day per account token),
    3 concurrent calls per source IP; excess returns HTTP 429.
  * Enphase Partner plan — 10,000 calls/month per application.

The budgeter is a cheap file-backed daily counter shared across processes
(``credentials/`` is bind-mounted rw into both containers, same as the AE
token cache). Charges are per ``(provider, scope, UTC day)``; when a charge
would exceed the configured budget it raises :class:`BudgetExhausted` — a
named refusal the caller degrades on (skip the cross-check, log, never skip
the primary serve), instead of burning the day's quota into 429s.

Budgets come from ``config/energy-sources.json`` → ``providers.<name>``.
Missing config means uncapped — only declared limits are enforced.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_STORE = _REPO_ROOT / "credentials" / "energy-request-budgets.json"


class BudgetExhausted(RuntimeError):
    """The day's request budget for (provider, scope) is spent."""

    def __init__(self, provider: str, scope: str, limit: int):
        self.provider, self.scope, self.limit = provider, scope, limit
        super().__init__(
            f"{provider} request budget exhausted for {scope!r} "
            f"({limit}/day) — deferring non-essential calls to tomorrow")


def _store_path() -> Path:
    env = os.environ.get("ENERGY_BUDGET_STORE")
    return Path(env) if env else _DEFAULT_STORE


def _utc_day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def provider_budgets(provider: str) -> dict:
    """The provider's budget block from energy-sources.json ({} if absent)."""
    try:
        from core.config_loader import config_path
        with open(config_path("energy-sources.json")) as f:
            cfg = json.load(f)
        return (cfg.get("providers") or {}).get(provider, {}) or {}
    except Exception:
        return {}


def charge(provider: str, scope: str, n: int = 1,
           daily_limit: int | None = None) -> int:
    """Record *n* requests against (provider, scope) for today.

    Returns the new count. Raises :class:`BudgetExhausted` when the charge
    would exceed *daily_limit* (or the provider's configured
    ``daily_request_budget_per_site`` when *daily_limit* is None). No limit
    configured → counted but never refused.

    File-locked so host + both containers share one ledger; entries for
    past days are pruned on write.
    """
    if daily_limit is None:
        limit_cfg = provider_budgets(provider).get("daily_request_budget_per_site")
        daily_limit = int(limit_cfg) if limit_cfg else 0
    day = _utc_day()
    key = f"{provider}:{scope}:{day}"
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # O_RDWR|O_CREAT, not "a+": append mode pins writes to EOF, and the
    # buffered write must be FLUSHED before the flock is released — a close-
    # time flush lands after unlock, so a reader in that window sees stale
    # bytes and the next charge silently loses counts.
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            raw = fh.read().strip()
            try:
                data = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            count = int(data.get(key, 0)) + n
            if daily_limit and count > daily_limit:
                raise BudgetExhausted(provider, scope, daily_limit)
            # prune stale days, keep the ledger tiny
            data = {k: v for k, v in data.items() if k.endswith(day)}
            data[key] = count
            fh.seek(0)
            fh.truncate()
            json.dump(data, fh)
            fh.flush()
            return count
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def spent(provider: str, scope: str) -> int:
    """Today's recorded request count for (provider, scope)."""
    try:
        data = json.loads(_store_path().read_text() or "{}")
    except (OSError, json.JSONDecodeError):
        return 0
    return int(data.get(f"{provider}:{scope}:{_utc_day()}", 0))
