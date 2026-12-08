#!/usr/bin/env python3
"""Refresh PT_TOKEN (PowerTrack REST bearer) via the shared AE token broker.

Thin CLI over ``core.providers.monitoring.token_broker.get_ae_token`` — the
access token doubles as the PowerTrack REST bearer (same api.alsoenergy.com
host). This script used to do its own password grant, which REVOKED every
other consumer's cached token (AlsoEnergy invalidates prior tokens on a new
login); the broker reuses the shared validated cache instead, so running
this no longer logs anyone else out.

Writes PT_TOKEN to .env.local and smoke-tests it against /Sites.

Usage: python3 scripts/pt_token_refresh.py [--push-cloud]
"""
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://api.alsoenergy.com"

sys.path.insert(0, str(ROOT))
from core.config_loader import tenant_project_id  # noqa: E402
from core.providers.monitoring.token_broker import get_ae_token  # noqa: E402

def main():
    try:
        access = get_ae_token()
    except RuntimeError as e:
        print(f"AUTH FAILED: {e}")
        sys.exit(1)

    # smoke test
    sreq = urllib.request.Request(f"{BASE}/Sites?page=1&pageSize=3",
        headers={"Authorization": f"Bearer {access}"})
    sites = json.load(urllib.request.urlopen(sreq, timeout=30))
    n = len(sites.get("items", sites if isinstance(sites, list) else []))
    print(f"token OK — /Sites responds ({n} sites in first page)")

    env = ROOT / ".env.local"
    lines = [l for l in env.read_text().splitlines() if not l.startswith("PT_TOKEN=")]
    lines.append(f"PT_TOKEN={access}")
    env.write_text("\n".join(lines) + "\n")
    print(f"PT_TOKEN written to {env}")

    if "--push-cloud" in sys.argv:
        import subprocess
        import os
        # Default gcloud identity (the gcloud-sipp universe pin was retired
        # 2026-08-14 — see docs/internal/DECISIONS.md).
        envv = dict(os.environ)
        project = os.environ.get("PROJECT_ID") or tenant_project_id()
        p = subprocess.run(["gcloud", "secrets", "versions", "add", "pt-token",
                            f"--project={project}", "--data-file=-"],
                           input=access.encode(), capture_output=True, env=envv)
        print("cloud secret pt-token:", "OK" if p.returncode == 0 else p.stderr.decode()[:200])

if __name__ == "__main__":
    main()
