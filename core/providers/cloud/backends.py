"""Cloud runtime storage backends — CloudStorage protocol + FSSpec-backed factory.

The runtime cloud-storage abstraction: a ``CloudStorage`` protocol mirroring the
object-store operations SIPP actually needs (put / get / delete / list / exists),
implemented over FSSpec filesystems (gcsfs / s3fs / adlfs). This keeps GCP, AWS,
and Azure behind one dependency-light interface.

Per the platform research: FSSpec (+gcsfs/s3fs/adlfs) is the actively maintained
runtime file-system abstraction (2026.x, BSD-3); Cloudbridge (MIT, 4.3.1) and
Apache Libcloud (Apache-2.0, 3.9.1) are noted richer fallbacks but are not hard
dependencies. Cloudbridge/Libcloud/Pulumi/LocalStack scope notes live in
docs/design/platform-agnostic-providers.md.
"""
from __future__ import annotations

import abc
from typing import Any, BinaryIO


class CloudStorage(abc.ABC):
    """Provider-neutral object-storage operations."""

    name: str = "cloud"

    @abc.abstractmethod
    def put(self, key: str, data: bytes | BinaryIO) -> None:
        """Write object bytes at ``key``."""

    @abc.abstractmethod
    def get(self, key: str) -> bytes:
        """Return object bytes at ``key``."""

    @abc.abstractmethod
    def delete(self, key: str) -> None:
        """Delete object at ``key`` (no-op if absent)."""

    @abc.abstractmethod
    def exists(self, key: str) -> bool:
        """Return True if the object exists."""

    @abc.abstractmethod
    def list(self, prefix: str = "") -> list[str]:
        """List object keys under ``prefix``."""


class _FSSpecCloudStorage(CloudStorage):
    """CloudStorage over an fsspec filesystem (gcsfs/s3fs/adlfs/local)."""

    name = "fsspec"

    def __init__(self, fs: Any, root: str = "") -> None:
        self._fs = fs
        self._root = root.strip("/")

    def _resolve(self, key: str) -> str:
        parts = [p for p in key.split("/") if p]
        rel = "/".join(parts)
        return f"{self._root}/{rel}" if self._root else rel

    def put(self, key: str, data: bytes | BinaryIO) -> None:
        target = self._resolve(key)
        if hasattr(data, "read"):
            with self._fs.open(target, "wb") as f:
                while True:
                    chunk = data.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
        else:
            with self._fs.open(target, "wb") as f:
                f.write(data)

    def get(self, key: str) -> bytes:
        with self._fs.open(self._resolve(key), "rb") as f:
            return f.read()

    def delete(self, key: str) -> None:
        target = self._resolve(key)
        if self._fs.exists(target):
            self._fs.rm(target)

    def exists(self, key: str) -> bool:
        return self._fs.exists(self._resolve(key))

    def list(self, prefix: str = "") -> list[str]:
        rel = self._resolve(prefix)
        if not self._fs.exists(rel):
            return []
        names = self._fs.find(rel)
        root = self._root + "/" if self._root else ""
        keys = []
        for n in names:
            key = n.lstrip("/")
            if root and key.startswith(root):
                key = key[len(root):]
            keys.append(key)
        return keys


def get_cloud_storage(provider: str = "fsspec", *, fs: Any = None,
                      root: str = "", **kwargs: Any) -> CloudStorage:
    """Return a CloudStorage instance.

    ``provider``:
      - "fsspec" (default)  → storage over the fsspec backend named in the
        ``backend`` kwarg ("gcs" | "s3" | "azure" | "local"), or a pre-built ``fs``.
    """
    if provider == "fsspec":
        if fs is None:
            backend = kwargs.pop("backend", "s3")
            if backend == "gcs":
                from gcsfs import GCSFileSystem
                fs = GCSFileSystem(**kwargs)
            elif backend == "s3":
                from s3fs import S3FileSystem
                fs = S3FileSystem(**kwargs)
            elif backend == "azure":
                from adlfs import AzureBlobFileSystem
                fs = AzureBlobFileSystem(**kwargs)
            elif backend == "local":
                from fsspec.implementations.memory import MemoryFileSystem
                fs = MemoryFileSystem()
            else:
                raise ValueError(f"unknown fsspec backend: {backend!r}")
        return _FSSpecCloudStorage(fs=fs, root=root)

    raise ValueError(f"unsupported cloud provider: {provider!r} "
                     "(expected 'fsspec')")


__all__ = ["CloudStorage", "get_cloud_storage"]