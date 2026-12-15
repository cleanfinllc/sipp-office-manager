"""Persisted OAuth token store for monitoring providers.

Enphase and Tesla both rotate their refresh token on every use: the old one
stops working and the response carries a replacement. That makes persistence a
correctness requirement, not an optimization — a rotation that isn't saved is a
credential that dies on the next run.

Two problems this module fixes:

1. **Env vars are one-time seeds.** ``ENPHASE_REFRESH_TOKEN`` / ``TESLA_REFRESH_TOKEN``
   in ``.env.local`` are only correct until the first rotation. Reading them in
   preference to the persisted value replays a dead token forever, which surfaces
   as a 401 that looks like a revoked credential.

2. **`config/` is mounted read-only in Docker**, so writing rotations back to
   ``config/monitoring.local.json`` silently fails in exactly the deployment that
   runs the agents. Rotations now go to a writable location instead.

3. **A cloud container has no writable store at all.** `credentials/` is
   bind-mounted read-write under docker-compose, but on Cloud Run the filesystem
   is ephemeral and the store file is not even in the image — so a rotation was
   written to a disk that ceased to exist, and the next execution replayed the
   seed token baked in at build time. That is the exact 401-looks-revoked
   failure this module exists to prevent, reproduced one deployment over:
   `/api/infra-check` reported "Enphase auth ok path failed: no systems
   returned". Rotations now also write back to the platform secret store, the
   way `core/mcp_oauth.py` already does for the PowerTrack token — same helper,
   not a second copy.

Resolution order when reading:  writable store -> cloud secret -> seed file.
The store wins so a rotation made during THIS execution is not shadowed by the
secret value resolved at container start.
Writes go to the writable store, and to the cloud secret when running on a
recognised cloud runtime.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from core.cloud_runtime import on_cloud

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[3]

# Read-only seed, committed to config/local/ conventions and mounted :ro in Docker.
SEED_FILE = REPO_ROOT / "config" / "monitoring.local.json"

# Writable store. credentials/ is bind-mounted read-write in docker-compose,
# unlike config/. Override with MONITORING_TOKEN_STORE.
DEFAULT_STORE = REPO_ROOT / "credentials" / "monitoring-tokens.json"


# Cloud persistence. The whole store travels as one secret, mounted into jobs as
# SECRET_MONITORING_TOKENS and rewritten on every rotation.
CLOUD_SECRET_NAME = "monitoring-tokens"
CLOUD_SECRET_ENV = "SECRET_MONITORING_TOKENS"


def store_path() -> Path:
    env = os.environ.get("MONITORING_TOKEN_STORE")
    return Path(env) if env else DEFAULT_STORE


def _on_cloud() -> bool:
    """True on a recognised cloud runtime. The signal list (and the K_JOB /
    CLOUD_RUN=1 traps it exists to avoid) lives in core/cloud_runtime.py —
    one definition shared with configure_logging and the QBO write-back gate,
    so one deployment cannot be treated as cloud by one module and local by
    another."""
    return on_cloud()


def _read_cloud_secret() -> dict:
    """The token store as mounted from the platform secret, or {}.

    Whitespace means "not configured": deploy.py seeds every version-less
    secret with a whitespace-only version because Cloud Run refuses a
    secret-ref that resolves to no version.
    """
    raw = os.environ.get(CLOUD_SECRET_ENV) or ""
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        log.warning("%s is not valid JSON (%s) — ignoring", CLOUD_SECRET_ENV, exc)
        return {}


def _read(path: Path) -> dict:
    try:
        if path.exists():
            return json.loads(path.read_text())
    except Exception as exc:
        log.debug("Monitoring overlay unreadable at %s: %s", path, exc)
    return {}


def load_section(name: str) -> dict:
    """Merged credentials for a provider.

    seed -> cloud secret -> writable store, last wins. The store is last because
    it holds anything rotated during THIS execution, while the cloud secret was
    resolved when the container started; reversing them makes a process replay
    the token it just retired.
    """
    return dict(_all_sections().get(name) or {})


def _all_sections() -> dict:
    """Every provider's merged section: seed -> cloud secret -> writable store.

    The seed FILE is skipped on a cloud runtime. It is a workstation convenience
    that, with no .dockerignore rule, was baked into the 10-14 jobs image
    carrying an Enphase refresh token rotated away weeks earlier; because the
    overlay's token beats the env seed, that stale file outranked a freshly
    uploaded `enphase-refresh-token` on every execution (401, 2026-10-19). In
    the cloud the seeds are the Secret-Manager-backed env vars and
    SECRET_MONITORING_TOKENS — never a file from the build context.
    """
    merged: dict = {}
    sources = [_read_cloud_secret(), _read(store_path())]
    if not _on_cloud():
        sources.insert(0, _read(SEED_FILE))
    for src in sources:
        for section, values in (src or {}).items():
            if isinstance(values, dict):
                merged.setdefault(section, {}).update(values)
    return merged


def reset_section(name: str, values: dict) -> bool:
    """Replace a provider's stored tokens outright.

    For re-auth scripts: they mint a brand-new refresh token and write it to
    ``.env.local``, but the store takes precedence over env, so a stale entry
    left here would silently shadow the new credential. Replacing (not merging)
    also drops the old access token and expiry.
    """
    path = store_path()
    data = _read(path)
    data[name] = dict(values)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2))
        return True
    except OSError as exc:
        log.warning("Could not reset %s tokens at %s: %s", name, path, exc)
        return False


def _write_token_to_secret_manager(secret_name: str, payload: bytes) -> None:
    """Thin seam over mcp_oauth's writer.

    Reuses that helper rather than repeating it — it already covers GCP Secret
    Manager, AWS Secrets Manager and Azure Key Vault. Imported lazily to keep
    this module free of a cloud dependency at import time, and named here so it
    is a patchable seam for tests.
    """
    from core.mcp_oauth import _write_token_to_secret_manager as _impl
    _impl(secret_name, payload)


def _persist_to_cloud(data: dict) -> None:
    """Write the whole store back to the platform secret. Never raises.

    Fire-and-forget by design, matching the helper: a telemetry token rotation
    must never take down the caller.
    """
    if not _on_cloud():
        return
    try:
        _write_token_to_secret_manager(
            CLOUD_SECRET_NAME, json.dumps(data, indent=2).encode())
    except Exception as exc:  # noqa: BLE001 — fire-and-forget, like the helper
        log.warning(
            "Could not persist rotated monitoring tokens to %s (%s). The next "
            "execution will replay the previous token and may fail with a 401.",
            CLOUD_SECRET_NAME, exc,
        )


def save_section(name: str, values: dict) -> bool:
    """Persist a provider's rotated tokens. False if the location isn't writable.

    Cloud write-back happens even when the local write fails: on Cloud Run the
    filesystem is ephemeral, so the secret — not the file — is the copy that
    actually has to survive.
    """
    path = store_path()
    # Start from EVERY section currently known — the cloud secret included —
    # not just the writable file. On Cloud Run that file is ephemeral and empty
    # at container start (nothing writes SECRET_MONITORING_TOKENS into it), so
    # building the payload from the file alone made each fresh container's
    # first writer overwrite the whole secret with its own section: v210-v216
    # held only alsoenergy, v218 only enphase (2026-10-20). An AlsoEnergy-only
    # job landing first after a PowerTrack expiry then erased the one copy of
    # the rotated Enphase token — the F-6 "chain is dead" recurrence.
    data = _all_sections()
    data.setdefault(name, {}).update(values)
    _persist_to_cloud(data)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2))
        try:
            path.chmod(0o600)
        except OSError:
            pass  # best effort; bind mounts may not permit it
        return True
    except OSError as exc:
        # Loud on purpose: a silent failure here means the next run replays a
        # dead token and the provider looks revoked.
        log.warning(
            "Could not persist rotated %s token to %s (%s). The next run will "
            "replay the previous token and may fail with a 401. Set "
            "MONITORING_TOKEN_STORE to a writable path.", name, path, exc,
        )
        return False
