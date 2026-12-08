"""QBO OAuth credential persistence — one definition.

``credentials/qbo-creds.json`` at the repo root is the CANONICAL location
(2026-06-12): multi-candidate resolution caused stale-twin drift, where a
fresh re-auth in one location was masked by an expired copy in another.

Intuit rotates the refresh token, so whoever refreshes last owns the chain.
On a cloud runtime the filesystem is ephemeral — a rotation not written back
to Secret Manager dies with the container, and the next execution starts
from a dead token (``invalid_grant``). That is exactly how the chain died
between 2026-08-17 and 2026-08-21: ``fetch-qbo-costs.py`` refreshed inside a
cloud job with no write-back while ``2-scan-qbo.py`` carried its own private
copy of one, so the secret went stale and every QBO agent — cloud and local —
failed until an interactive re-auth.

Every script that persists QBO credentials must call :func:`save_creds`;
``tests/unit/test_qbo_creds_writeback.py`` scans the consumers and pins the
write-back gate (``CLOUD_RUN_JOB`` fires it, the compose-entrypoint
``CLOUD_RUN=1`` flag does not — see ``core/cloud_runtime.py``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from core.cloud_runtime import on_cloud

REPO_ROOT = Path(__file__).resolve().parent.parent
SECRET_NAME = "qbo-creds"


def creds_path() -> Path:
    """Canonical location: <repo>/credentials/qbo-creds.json."""
    return REPO_ROOT / "credentials" / "qbo-creds.json"


def save_creds(creds: dict, path: str | Path | None = None) -> None:
    """Persist QBO credentials to the canonical file, and — on a real cloud
    runtime — write them back to Secret Manager so the rotation survives the
    container."""
    p = Path(path) if path else creds_path()
    p.write_text(json.dumps(creds, indent=2), encoding="utf-8")
    if on_cloud():
        _write_back_secret(creds)


def _project_id() -> str:
    """PROJECT_ID env (set by cloud-entrypoint.sh) or tenant.json — never a
    hardcoded placeholder, which silently addressed a non-existent project."""
    pid = (os.environ.get("PROJECT_ID") or "").strip()
    if pid:
        return pid
    from core.config_loader import get_config

    return str(get_config("tenant").get("gcp_project_id") or "").strip()


def _write_back_secret(creds: dict) -> None:
    project_id = _project_id()
    if not project_id or project_id.startswith("CHANGE_ME"):
        print(
            "[cloud] WARNING: no GCP project id (PROJECT_ID / tenant.json) — "
            "rotated QBO credentials NOT written back to Secret Manager"
        )
        return
    try:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        parent = f"projects/{project_id}/secrets/{SECRET_NAME}"
        payload = json.dumps(creds, indent=2).encode("utf-8")
        client.add_secret_version(
            request={"parent": parent, "payload": {"data": payload}}
        )
        print(
            "[cloud] QBO credentials written back to Secret Manager "
            "(rotated refresh token saved)"
        )
    except Exception as e:  # noqa: BLE001 — the run must not die on write-back
        print(f"[cloud] WARNING: could not write QBO creds back to Secret Manager: {e}")
        print(
            "[cloud] This run will succeed but the NEXT cloud run may start "
            "from a dead refresh token. Re-upload manually."
        )
