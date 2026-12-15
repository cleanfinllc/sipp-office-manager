"""Storage provider factory — returns GCSFileStore, GDriveFileStore, or S3FileStore."""
from __future__ import annotations
import os

from .base import FileStore

def _tenant_gdrive_folder():
    """Load the default Google Drive base folder from tenant.json."""
    try:
        from core.config_loader import get_config
        return get_config("tenant").get("gdrive_base_folder", "")
    except Exception:
        return ""

def _tenant_gdrive_folder_id():
    """Load the default Google Drive base folder ID from tenant.json."""
    try:
        from core.config_loader import get_config
        return get_config("tenant").get("gdrive_base_folder_id", "")
    except Exception:
        return ""

def get_storage_provider(config: dict | None = None) -> FileStore:
    """
    Return the appropriate FileStore for the current environment.

    Respects explicit config["backend"] setting:
      "gdrive"      → GDriveFileStore (Google Drive; default)
      "s3"          → S3FileStore (AWS S3 bucket)
      "onedrive"    → OneDriveFileStore (Microsoft 365 OneDrive via Graph)
      "sharepoint"  → SharePointFileStore (SharePoint site library via Graph)
      "fsspec"      → FSSpecBridge (object storage: gcs/s3/azure via fsspec)
      "auto"        → environment-based selection (default)

    Auto mode priority:
      1. S3FileStore     — if S3_BUCKET env var is present (AWS deployment)
      2. GCSFileStore    — if GCS_BUCKET is present + Cloud Run env detected
      3. SharePoint      — if SHAREPOINT_SITE_ID is set
      4. OneDrive        — if ONEDRIVE_ENABLED is set
      5. GDriveFileStore — default everywhere else (local dev + Cloud Run)

    config keys (all optional, fall back to defaults):
      backend:              "auto" | "gdrive" | "s3" | "onedrive" | "sharepoint" | "fsspec"
      s3_bucket / s3_prefix:        S3 overrides
      gcs_bucket / gcs_prefix:      GCS overrides
      gdrive_base_folder:           loaded from tenant.json if not in config
      gdrive_base_folder_id:        Drive folder ID (optional)
      onedrive_base_folder:         OneDrive root subfolder (optional)
      sharepoint_site_id:           SharePoint site id (required for "sharepoint")
      fsspec_backend:               "gcs" | "s3" | "azure" (for "fsspec")
    """
    cfg = config or {}
    backend = cfg.get("backend", "auto")

    # --- Explicit backend selection ---
    if backend == "gdrive":
        from .gdrive import GDriveFileStore
        base_folder = cfg.get("gdrive_base_folder") or _tenant_gdrive_folder()
        base_folder_id = os.getenv("GDRIVE_BASE_FOLDER_ID") or cfg.get("gdrive_base_folder_id") or _tenant_gdrive_folder_id()
        return GDriveFileStore(base_folder_name=base_folder, base_folder_id=base_folder_id or None)

    if backend == "s3":
        from .s3 import S3FileStore
        bucket = cfg.get("s3_bucket") or os.getenv("S3_BUCKET", "")
        prefix = cfg.get("s3_prefix", "files")
        return S3FileStore(bucket=bucket, prefix=prefix)

    if backend == "onedrive":
        from .onedrive import OneDriveFileStore
        return OneDriveFileStore(
            base_folder=cfg.get("onedrive_base_folder", ""),
        )

    if backend == "sharepoint":
        from .sharepoint import SharePointFileStore
        site_id = cfg.get("sharepoint_site_id") or os.getenv("SHAREPOINT_SITE_ID", "")
        if not site_id:
            raise ValueError("backend 'sharepoint' requires config['sharepoint_site_id']")
        return SharePointFileStore(
            site_id=site_id,
            base_folder=cfg.get("sharepoint_base_folder", ""),
        )

    if backend == "fsspec":
        from .fsspec_bridge import FSSpecBridge
        return FSSpecBridge(
            backend=cfg.get("fsspec_backend", "s3"),
            root=cfg.get("fsspec_root", ""),
        )

    # --- Auto: environment-based selection ---

    # S3: takes priority when S3_BUCKET is set (AWS deployment — no Cloud Run flags)
    s3_bucket = cfg.get("s3_bucket") or os.getenv("S3_BUCKET")
    if s3_bucket:
        from .s3 import S3FileStore
        prefix = cfg.get("s3_prefix", "files")
        return S3FileStore(bucket=s3_bucket, prefix=prefix)

    # GCS: Cloud Run deployment
    if (os.getenv("K_SERVICE") or os.getenv("K_JOB") or os.getenv("CLOUD_RUN")
            or os.getenv("CLOUD_PLATFORM")):
        # Prefer GCS — service accounts can write to GCS natively
        bucket = cfg.get("gcs_bucket") or os.getenv("GCS_BUCKET")
        if bucket:
            from .gcs import GCSFileStore
            prefix = cfg.get("gcs_prefix", "files")
            return GCSFileStore(bucket_name=bucket, prefix=prefix)

        # Fallback to GDrive (needs shared drive or OAuth token)
        from .gdrive import GDriveFileStore
        base_folder = cfg.get("gdrive_base_folder") or _tenant_gdrive_folder()
        base_folder_id = os.getenv("GDRIVE_BASE_FOLDER_ID") or cfg.get("gdrive_base_folder_id") or _tenant_gdrive_folder_id()
        return GDriveFileStore(base_folder_name=base_folder, base_folder_id=base_folder_id or None)

    # SharePoint: if SHAREPOINT_SITE_ID is set (documented auto-mode priority 3)
    sharepoint_site_id = cfg.get("sharepoint_site_id") or os.getenv("SHAREPOINT_SITE_ID")
    if sharepoint_site_id:
        from .sharepoint import SharePointFileStore
        return SharePointFileStore(
            site_id=sharepoint_site_id,
            base_folder=cfg.get("sharepoint_base_folder", ""),
        )

    # OneDrive: if ONEDRIVE_ENABLED is set (documented auto-mode priority 4)
    if os.getenv("ONEDRIVE_ENABLED") or cfg.get("onedrive_enabled"):
        from .onedrive import OneDriveFileStore
        return OneDriveFileStore(
            base_folder=cfg.get("onedrive_base_folder", ""),
        )

    # Default (local dev): Google Drive — no local filesystem backend.
    from .gdrive import GDriveFileStore
    base_folder = cfg.get("gdrive_base_folder") or _tenant_gdrive_folder()
    base_folder_id = os.getenv("GDRIVE_BASE_FOLDER_ID") or cfg.get("gdrive_base_folder_id") or _tenant_gdrive_folder_id()
    return GDriveFileStore(base_folder_name=base_folder, base_folder_id=base_folder_id or None)


def get_configured_store() -> FileStore:
    """The tenant's CONFIGURED file store (``storage.json``) — the one to use
    whenever two processes must agree on where a file lives.

    ``get_storage_provider()`` with no config is "auto": it picks the backend
    from the ENVIRONMENT. The Cloud Run jobs have ``GCS_BUCKET`` and the
    dashboard service did not, so the lender packager uploaded its packs to
    the bucket while the dashboard looked in Drive — every download 404'd,
    before and after the first fix (found live 2026-11-13). A file one process
    writes and another reads goes through this function on BOTH sides.
    """
    from core.config_loader import get_config
    return get_storage_provider(get_config("storage") or None)
