"""Cloud provider abstraction — runtime object-storage across GCP/Azure/AWS.

The runtime story is object storage, unified behind a small protocol and backed
by FSSpec (gcsfs/s3fs/adlfs) — the actively maintained abstraction validated in
the platform research. Cloudbridge/Libcloud are noted as richer fallbacks if
multi-CSP VM/function ops are ever required; they are NOT hard dependencies.

Backends are imported lazily so the package imports cleanly without any cloud
SDK installed.
"""
from __future__ import annotations

from .backends import CloudStorage, get_cloud_storage

__all__ = ["CloudStorage", "get_cloud_storage"]