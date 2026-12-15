#!/usr/bin/env python3
"""Seed monitoring client credentials from the environment into the token store.

Writes the non-rotating client credentials (TESLA_CLIENT_ID/SECRET,
ENPHASE_API_KEY/CLIENT_ID/CLIENT_SECRET) from the environment (.env.local is
auto-loaded) into BOTH monitoring-token locations:

  * the seed file  (config/monitoring.local.json — gitignored, baked into
    images at build time), and
  * the writable store (credentials/monitoring-tokens.json — uploaded to the
    `monitoring-tokens` secret, which cloud jobs read as
    SECRET_MONITORING_TOKENS with no rebuild).

Why here and not four more env-sourced value-secrets: those sit as whitespace
backstops when nobody remembers to set the env var at deploy time (F-7 — three
instances in one day), and the failure then surfaces at consumption with a
misleading error. The token store already has a complete distribution story.

Whitespace values are refused — writing one would recreate exactly the backstop
problem this exists to avoid. Rotating tokens (refresh/access) are deliberately
NOT seeded here; they are owned by the rotation machinery.

Usage:
    set -a; . ./.env.local; set +a        # or export the vars directly
    python3 scripts/seed_monitoring_credentials.py
    gcloud secrets versions add monitoring-tokens \
        --data-file=credentials/monitoring-tokens.json --project <project>
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# provider section -> {store key: env var}. Client credentials only — never
# the rotating tokens.
CLIENT_CREDENTIALS: dict[str, dict[str, str]] = {
    "tesla": {
        "client_id": "TESLA_CLIENT_ID",
        "client_secret": "TESLA_CLIENT_SECRET",
    },
    "enphase": {
        "api_key": "ENPHASE_API_KEY",
        "client_id": "ENPHASE_CLIENT_ID",
        "client_secret": "ENPHASE_CLIENT_SECRET",
    },
}


def _load_env_local() -> None:
    env_file = ROOT / ".env.local"
    if not env_file.exists():
        return
    from core.env_local import apply_env_local   # compose `$$` -> `$`
    apply_env_local(env_file)


def _merge_into(path: Path, written: dict[str, dict[str, str]]) -> None:
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            print(f"  WARN: {path} is not valid JSON — refusing to overwrite it",
                  file=sys.stderr)
            return
    for section, values in written.items():
        data.setdefault(section, {}).update(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def seed_from_env() -> dict[str, dict[str, str]]:
    """Collect non-empty client credentials from env and write both stores.

    Returns {section: {key: value}} for what was actually written. Whitespace
    counts as absent — the backstop contract, enforced at the source this time.
    """
    written: dict[str, dict[str, str]] = {}
    for section, keys in CLIENT_CREDENTIALS.items():
        vals = {}
        for store_key, env_var in keys.items():
            v = os.environ.get(env_var, "").strip()
            if v:
                vals[store_key] = v
        if vals:
            written[section] = vals

    if written:
        from core.providers.monitoring.local_overlay import SEED_FILE, store_path
        _merge_into(SEED_FILE, written)
        _merge_into(store_path(), written)
    return written


def main() -> int:
    _load_env_local()
    written = seed_from_env()
    if not written:
        print("Nothing to seed: none of the client-credential env vars are set "
              "(whitespace counts as unset).")
        for section, keys in CLIENT_CREDENTIALS.items():
            print(f"  {section}: {', '.join(keys.values())}")
        return 1
    for section, vals in written.items():
        print(f"  seeded {section}: {', '.join(sorted(vals))}")
    print("\nNow push the store to the cloud:\n"
          "  gcloud secrets versions add monitoring-tokens "
          "--data-file=credentials/monitoring-tokens.json --project <project>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
