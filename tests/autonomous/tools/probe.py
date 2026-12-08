#!/usr/bin/env python3
"""probe.py — authenticated HTTP without a browser.

Wraps requests with the IAP bearer token to establish ground truth before and
after a UI action. Enforces the MUTATION ALLOWLIST: a non-GET to a
non-allowlisted path exits non-zero and refuses. ``--allow-writes`` opts into
the ``writes_scratch`` tier: ``PUT /api/me/prompts`` (the agent's own user
prompts, reversible) and ``POST /api/storage/scenarios`` (a scratch BESS
scenario the scenario's cleanup deletes). Everything else — AP
approve/dismiss/delete, Drive inbox moves, terms ingest apply, contracts,
billing, budget, admin CRUD — requires a named per-scenario opt-in the
operator types; probe.py has no such flag by design.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from tests.cloud_auth import dashboard_url, identity_token  # noqa: E402

# The writes_scratch tier — the ONLY mutations an autonomous session may make
# without a named per-scenario opt-in. Reversible / cleaned-up by design.
WRITES_SCRATCH: frozenset[str] = frozenset({
    "PUT /api/me/prompts",
    "POST /api/storage/scenarios",
})


def allow_mutation(method: str, path: str, allow_writes: bool) -> tuple[bool, str]:
    """(allowed, reason). GETs always pass; non-GETs need --allow-writes AND a
    path on the writes_scratch tier."""
    method = method.upper()
    if method == "GET":
        return True, "read-only"
    if not allow_writes:
        return False, "mutation blocked: --allow-writes not passed"
    if f"{method} {path}" in WRITES_SCRATCH:
        return True, "writes_scratch allowlisted"
    return False, (
        f"mutation blocked: {method} {path} is not on the writes_scratch allowlist"
    )


def request(method: str, path: str, data: dict | None, timeout: int,
            allow_writes: bool) -> int:
    """Run one authenticated request against the dashboard. Returns exit code."""
    allowed, reason = allow_mutation(method, path, allow_writes)
    if not allowed:
        print(f"REFUSED: {reason}", file=sys.stderr)
        return 2
    url = dashboard_url() + path
    headers = {"Authorization": f"Bearer {identity_token()}", "Content-Type": "application/json"}
    try:
        r = requests.request(method, url, headers=headers, json=data, timeout=timeout)
    except requests.RequestException as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    body = r.text
    if r.headers.get("content-type", "").startswith("application/json"):
        try:
            body = json.dumps(r.json(), separators=(",", ":"))
        except Exception:
            pass
    print(f"{method} {path} -> {r.status_code} ({reason})")
    print(body[:2000])
    return 0 if r.status_code < 400 else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("path", help="absolute API path, e.g. /api/runs?limit=1")
    p.add_argument("--method", default="GET")
    p.add_argument("--data", default=None, help="JSON body for POST/PUT/PATCH")
    p.add_argument("--allow-writes", action="store_true",
                   help="enable the writes_scratch tier (see module docstring)")
    p.add_argument("--timeout", type=int, default=60)
    args = p.parse_args()

    data = json.loads(args.data) if args.data else None
    return request(args.method, args.path, data, args.timeout, args.allow_writes)


if __name__ == "__main__":
    raise SystemExit(main())
