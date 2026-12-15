"""FSSpecBridge — FileStore protocol over FSSpec-backed object storage.

Bridges the repo's ``FileStore`` protocol to fsspec filesystems for cloud object
storage:
  - GCS        → gcsfs.GCSFileSystem
  - AWS S3     → s3fs.S3FileSystem
  - Azure Blob → adlfs.AzureBlobFileSystem (``az://`` / ``abfs://``)

FSSpec is already present via ``s3fs`` in requirements; gcsfs/adlfs are optional
extras imported lazily. This gives the runtime cloud-storage story the design
outline calls for, unified behind one protocol.
"""
from __future__ import annotations

import fnmatch
import tempfile
from pathlib import Path
from typing import Any

from .base import FileStore


class FSSpecBridge(FileStore):
    """FileStore implemented by delegating to an fsspec filesystem.

    The filesystem is built once from ``backend`` ("gcs"|"s3"|"azure") + kwargs,
    or a pre-built ``fs`` object may be supplied directly (useful for tests and
    for the in-memory/local filesystems).
    """

    def __init__(
        self,
        *,
        backend: str = "s3",
        fs: Any = None,
        root: str = "",
        **fs_kwargs: Any,
    ) -> None:
        self._backend = backend
        self._fs = fs
        self._root = root.strip("/")
        self._fs_kwargs = fs_kwargs

    def _get_fs(self) -> Any:
        if self._fs is not None:
            return self._fs
        if self._backend == "gcs":
            from gcsfs import GCSFileSystem
            self._fs = GCSFileSystem(**self._fs_kwargs)
        elif self._backend == "s3":
            from s3fs import S3FileSystem
            self._fs = S3FileSystem(**self._fs_kwargs)
        elif self._backend == "azure":
            from adlfs import AzureBlobFileSystem
            self._fs = AzureBlobFileSystem(**self._fs_kwargs)
        elif self._backend == "local":
            # "local" means the in-memory fsspec filesystem — consistent with
            # get_cloud_storage(), which maps backend="local" to MemoryFileSystem.
            import fsspec
            self._fs = fsspec.filesystem("memory")
        else:
            raise ValueError(f"unknown fsspec backend: {self._backend!r}")
        return self._fs

    def _resolve(self, path: str) -> str:
        parts = [p for p in path.split("/") if p]
        rel = "/".join(parts)
        return f"{self._root}/{rel}" if self._root else rel

    # ── Core FileStore API ──────────────────────────────────────────────────

    def read_bytes(self, path: str) -> bytes:
        with self._get_fs().open(self._resolve(path), "rb") as f:
            return f.read()

    def write_bytes(self, path: str, data: bytes) -> None:
        fs = self._get_fs()
        target = self._resolve(path)
        if fs.isdir(target):
            raise IsADirectoryError(target)
        with fs.open(target, "wb") as f:
            f.write(data)

    def list_files(self, path: str = "", pattern: str = "*",
                   recursive: bool = False) -> list[dict]:
        fs = self._get_fs()
        rel = self._resolve(path)
        if not fs.exists(rel):
            return []
        names = fs.find(rel) if recursive else fs.ls(rel, detail=False)
        out = []
        for n in names:
            if fs.isdir(n):
                continue
            name = n.rstrip("/").rsplit("/", 1)[-1]
            if pattern != "*" and not fnmatch.fnmatch(name, pattern):
                continue
            info = fs.info(n)
            out.append({
                "name": name,
                "path": n,
                "size": info.get("size"),
                "modified": str(info.get("LastModified", info.get("mtime", ""))),
                "is_dir": False,
            })
        return out

    def list_folders(self, path: str = "") -> list[dict]:
        fs = self._get_fs()
        rel = self._resolve(path)
        if not fs.exists(rel):
            return []
        out = []
        for n in fs.ls(rel, detail=False):
            if fs.isdir(n):
                out.append({
                    "name": n.rstrip("/").rsplit("/", 1)[-1],
                    "path": n,
                    "size": None,
                    "modified": "",
                    "is_dir": True,
                })
        return out

    def exists(self, path: str) -> bool:
        return self._get_fs().exists(self._resolve(path))

    def makedirs(self, path: str) -> None:
        self._get_fs().makedirs(self._resolve(path), exist_ok=True)

    def move(self, src_path: str, dst_folder: str) -> str:
        fs = self._get_fs()
        src = self._resolve(src_path)
        dst_dir = self._resolve(dst_folder)
        fs.makedirs(dst_dir, exist_ok=True)
        name = src.rstrip("/").rsplit("/", 1)[-1]
        dest = f"{dst_dir.rstrip('/')}/{name}"
        fs.mv(src, dest)
        return dest

    def delete(self, path: str) -> None:
        fs = self._get_fs()
        target = self._resolve(path)
        if fs.exists(target):
            fs.rm(target)

    def download_to_temp(self, path: str) -> Path:
        data = self.read_bytes(path)
        suffix = Path(path).suffix or ".bin"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        tmp.write(data)
        tmp.close()
        return Path(tmp.name)


__all__ = ["FSSpecBridge"]