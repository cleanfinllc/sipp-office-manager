#!/usr/bin/env python3
"""SIPP Google Drive MCP Server — FastMCP (stdio transport).

Exposes the repo's NATIVE Google Drive storage provider as MCP tools, acting
as the configured delegated Workspace subject (tenant.json `gmail_delegated_user`)
via the service account's domain-wide delegation — the same auth path the monthly
bank downloader and file renamer use. Read-only. No OAuth token file, no GCP MCP.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp.server.fastmcp import FastMCP

from core.config_loader import get_config
from core.providers.storage.factory import get_storage_provider

mcp = FastMCP("sipp-gdrive")

_store_instance = None


def _store():
    global _store_instance
    if _store_instance is None:
        _store_instance = get_storage_provider(get_config("storage"))
    return _store_instance


@mcp.tool()
def list_folder(path: str = "") -> list:
    """List files directly under a Drive folder (provider-relative)."""
    return _store().list_files(path)


@mcp.tool()
def list_folder_recursive(path: str = "") -> list:
    """List all files under a Drive folder, recursing into subfolders."""
    return _store().list_files(path, recursive=True)


@mcp.tool()
def list_folders(path: str = "") -> list:
    """List subfolders directly under a Drive folder (provider-relative)."""
    return _store().list_folders(path)


@mcp.tool()
def read_file_bytes(path: str) -> bytes:
    """Read the raw bytes of a Drive file at the provider-relative path."""
    return _store().read_bytes(path)


@mcp.tool()
def resolve_path(path: str):
    """Resolve a provider-relative file path to its Drive file id."""
    store = _store()
    file_id = store._get_file_id(path)
    if not file_id:
        return None
    return {"file_id": file_id, "name": path.rsplit("/", 1)[-1]}


def main():
    mcp.run()


if __name__ == "__main__":
    main()