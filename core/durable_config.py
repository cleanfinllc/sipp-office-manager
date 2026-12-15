"""Config a RUNNING deployment edits must outlive the container.

On Cloud Run the filesystem is the container's: a file the dashboard writes
under ``config/local/`` vanishes on the next restart or deploy. The AP Vendor
Editor said "Saves directly to vendor-map.json — no redeployment needed" and
every edit was silently lost that way (found 2026-11-13).

The deployment already has a durable place for exactly this: the config
bucket, which ``cloud-entrypoint.sh`` copies over ``/app/config/`` at every
container start (``core/billing_parties.py`` persists learned billing parties
there). ``persist()`` writes the same relative path into that bucket when
``GCS_BUCKET`` is set, so the dashboard and every job read the edit after
their next start. Without a bucket (local deployments) the local file IS the
durable copy and nothing else happens.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)

_ROOT = Path(__file__).resolve().parents[1]


def bucket() -> str:
    return os.environ.get("GCS_BUCKET", "").strip()


def object_name(path: Path) -> str:
    """The bucket object for a file under the repo's ``config/`` tree."""
    rel = Path(path).resolve().relative_to(_ROOT)
    if rel.parts[:1] != ("config",):
        raise ValueError(f"{rel} is not under config/ — the entrypoint only restores config/")
    return rel.as_posix()


def persist(path: Path, data: dict) -> str:
    """Mirror ``data`` (already written to ``path``) to the config bucket.

    Returns where the durable copy lives: ``gs://...`` or ``"local"``. Raises
    when a bucket is configured and the upload fails — a save that will be lost
    on restart must not report success.
    """
    name = bucket()
    if not name:
        return "local"
    obj = object_name(path)
    from google.cloud import storage
    blob = storage.Client().bucket(name).blob(obj)
    blob.upload_from_string(json.dumps(data, indent=2, ensure_ascii=False),
                            content_type="application/json")
    where = f"gs://{name}/{obj}"
    logger.info("durable_config_saved", store=where)
    return where
