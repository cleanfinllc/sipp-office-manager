"""GCSFileStore — reads/writes Google Cloud Storage buckets.

Used by Cloud Run agents that need file I/O but can't use Google Drive
(service accounts have no Drive storage quota). Falls back naturally
to the sipp-<project>-data bucket provisioned during setup.
"""
from __future__ import annotations

import fnmatch
import tempfile
from pathlib import Path

from .base import FileStore

class GCSFileStore(FileStore):
    """
    FileStore implementation backed by a GCS bucket.

    In Cloud Run, authentication uses the attached service account via
    google.auth.default(). The bucket must already exist and the SA
    must have roles/storage.objectCreator + roles/storage.objectViewer.
    """

    def __init__(self, bucket_name: str, prefix: str = "files"):
        from google.cloud import storage
        self._client = storage.Client()
        self._bucket = self._client.bucket(bucket_name)
        self._prefix = prefix.rstrip("/")

    def _blob_name(self, path: str) -> str:
        """Convert a provider-relative path to a GCS object name."""
        return f"{self._prefix}/{path}" if path else self._prefix

    # ── Core read / write ─────────────────────────────────────────────────────

    def read_bytes(self, path: str) -> bytes:
        blob = self._bucket.blob(self._blob_name(path))
        if not blob.exists():
            raise FileNotFoundError(f"GCS object not found: {path}")
        return blob.download_as_bytes()

    def write_bytes(self, path: str, data: bytes) -> None:
        # Ensure parent "folder" marker exists (GCS is flat, but this
        # keeps list_folders consistent)
        parts = path.split("/")
        if len(parts) > 1:
            parent = "/".join(parts[:-1])
            parent_blob = self._bucket.blob(self._blob_name(parent) + "/")
            if not parent_blob.exists():
                parent_blob.upload_from_string(b"", content_type="application/x-directory")
        blob = self._bucket.blob(self._blob_name(path))
        # Detect mime type from extension
        suffix = Path(path).suffix.lower()
        mime_map = {
            ".pdf": "application/pdf",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".csv": "text/csv",
            ".json": "application/json",
            ".txt": "text/plain",
        }
        content_type = mime_map.get(suffix, "application/octet-stream")
        blob.upload_from_string(data, content_type=content_type)

    # ── Directory operations ──────────────────────────────────────────────────

    def list_files(self, path: str, pattern: str = "*") -> list[dict]:
        prefix = self._blob_name(path) + "/"
        results = []
        for blob in self._bucket.list_blobs(prefix=prefix, delimiter="/"):
            if blob.name.endswith("/"):
                continue  # skip folder markers
            name = blob.name[len(prefix):]
            if not name or not fnmatch.fnmatch(name, pattern):
                continue
            rel = f"{path}/{name}" if path else name
            results.append({
                "name": name,
                "path": rel,
                "size": blob.size or 0,
                "modified": blob.updated.isoformat() if blob.updated else "",
            })
        return results

    def list_folders(self, path: str) -> list[dict]:
        prefix = self._blob_name(path) + "/"
        results = []
        for blob in self._bucket.list_blobs(prefix=prefix, delimiter="/"):
            pass  # consume blobs to populate prefixes
        # The iterator sets .prefixes after full iteration
        # Use a separate call for prefixes
        iterator = self._bucket.list_blobs(prefix=prefix, delimiter="/")
        list(iterator)  # consume
        for pfx in iterator.prefixes:
            # pfx is like "files/Invoices/OM - Entity 1/"
            folder_rel = pfx[len(self._prefix) + 1:].rstrip("/")
            name = folder_rel.split("/")[-1]
            results.append({"name": name, "path": folder_rel})
        return results

    def exists(self, path: str) -> bool:
        blob = self._bucket.blob(self._blob_name(path))
        return blob.exists()

    def makedirs(self, path: str) -> None:
        # GCS is flat — just create a zero-byte folder marker
        blob_name = self._blob_name(path) + "/"
        blob = self._bucket.blob(blob_name)
        if not blob.exists():
            blob.upload_from_string(b"", content_type="application/x-directory")

    def move(self, src_path: str, dst_folder: str) -> str:
        src_blob = self._bucket.blob(self._blob_name(src_path))
        if not src_blob.exists():
            raise FileNotFoundError(f"GCS object not found: {src_path}")
        name = src_path.split("/")[-1]
        dst_path = f"{dst_folder}/{name}"
        dst_blob = self._bucket.blob(self._blob_name(dst_path))
        # Copy then delete
        self._bucket.copy_blob(src_blob, self._bucket, dst_blob.name)
        src_blob.delete()
        return dst_path

    def delete(self, path: str) -> None:
        blob = self._bucket.blob(self._blob_name(path))
        if blob.exists():
            blob.delete()

    # ── download_to_temp: copies to /tmp ───────────────────────────────────────

    def download_to_temp(self, path: str) -> Path:
        data = self.read_bytes(path)
        suffix = Path(path).suffix or ".bin"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        tmp.write(data)
        tmp.close()
        return Path(tmp.name)