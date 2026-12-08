"""S3FileStore — reads/writes AWS S3 buckets.

Used by deployments on AWS (Lambda, ECS, EC2) as the GCS equivalent.
Authentication uses boto3 default credential chain: instance profile,
environment variables (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY),
or ~/.aws/credentials. No explicit credentials in code.
"""
from __future__ import annotations

import fnmatch
import tempfile
from datetime import timezone
from pathlib import Path

from .base import FileStore

class S3FileStore(FileStore):
    """
    FileStore implementation backed by an S3 bucket.

    bucket: S3 bucket name (without s3:// prefix)
    prefix: sub-path within bucket, default "files" (mirrors GCSFileStore convention)

    All provider-relative paths navigate under bucket/prefix.
    """

    def __init__(self, bucket: str, prefix: str = "files"):
        import s3fs
        self._bucket = bucket.rstrip("/")
        self._prefix = prefix.strip("/")
        self._fs = s3fs.S3FileSystem(anon=False)

    def _full(self, path: str) -> str:
        """Convert provider-relative path to full S3 path (bucket/prefix/path)."""
        parts = [self._bucket]
        if self._prefix:
            parts.append(self._prefix)
        if path:
            parts.append(path.lstrip("/"))
        return "/".join(parts)

    def _rel(self, full_path: str) -> str:
        """Strip bucket/prefix/ from a full S3 path to get provider-relative path."""
        base = f"{self._bucket}/{self._prefix}/"
        if full_path.startswith(base):
            return full_path[len(base):]
        base_no_prefix = f"{self._bucket}/"
        if full_path.startswith(base_no_prefix):
            return full_path[len(base_no_prefix):]
        return full_path

    # ── Core read / write ─────────────────────────────────────────────────────

    def read_bytes(self, path: str) -> bytes:
        key = self._full(path)
        if not self._fs.exists(key):
            raise FileNotFoundError(f"S3 object not found: {path}")
        with self._fs.open(key, "rb") as f:
            return f.read()

    def write_bytes(self, path: str, data: bytes) -> None:
        key = self._full(path)
        with self._fs.open(key, "wb") as f:
            f.write(data)

    # ── Directory operations ──────────────────────────────────────────────────

    def list_files(
        self, path: str, pattern: str = "*",
        recursive: bool = False, modified_after: str | None = None
    ) -> list[dict]:
        base = self._full(path)
        try:
            if recursive:
                raw = self._fs.find(base, detail=True)
                # find() returns a dict {full_path: info} when detail=True
                infos = [v for v in raw.values() if v.get("type") == "file"]
            else:
                items = self._fs.ls(base, detail=True)
                infos = [i for i in items if i.get("type") == "file"]
        except FileNotFoundError:
            return []
        except Exception:
            return []

        results = []
        for info in infos:
            name = info["name"].rstrip("/").split("/")[-1]
            if not fnmatch.fnmatch(name, pattern):
                continue
            rel = self._rel(info["name"])
            # Normalise modified timestamp
            lm = info.get("LastModified")
            if lm is None:
                modified = ""
            elif hasattr(lm, "isoformat"):
                # datetime from s3fs is timezone-aware; normalise to ISO str
                modified = lm.astimezone(timezone.utc).isoformat()
            else:
                modified = str(lm)
            if modified_after and modified and modified < modified_after:
                continue
            results.append({
                "name": name,
                "path": rel,
                "size": int(info.get("size", 0)),
                "modified": modified,
            })
        return results

    def list_folders(self, path: str) -> list[dict]:
        base = self._full(path)
        try:
            items = self._fs.ls(base, detail=True)
        except FileNotFoundError:
            return []
        except Exception:
            return []
        results = []
        for info in items:
            if info.get("type") == "directory":
                name = info["name"].rstrip("/").split("/")[-1]
                rel = self._rel(info["name"].rstrip("/"))
                results.append({"name": name, "path": rel})
        return results

    def exists(self, path: str) -> bool:
        return self._fs.exists(self._full(path))

    def makedirs(self, path: str) -> None:
        pass  # S3 has no real directories; writing a file creates the path

    def move(self, src_path: str, dst_folder: str) -> str:
        src = self._full(src_path)
        name = src_path.rstrip("/").split("/")[-1]
        dst_path = f"{dst_folder}/{name}"
        dst = self._full(dst_path)
        self._fs.mv(src, dst)
        return dst_path

    def delete(self, path: str) -> None:
        key = self._full(path)
        if self._fs.exists(key):
            self._fs.rm(key)

    # ── download_to_temp override ─────────────────────────────────────────────

    def download_to_temp(self, path: str) -> Path:
        """Download to a temp file (same pattern as GCSFileStore)."""
        data = self.read_bytes(path)
        suffix = Path(path).suffix or ".bin"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        tmp.write(data)
        tmp.close()
        return Path(tmp.name)