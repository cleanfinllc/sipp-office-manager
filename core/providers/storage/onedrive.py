"""OneDriveFileStore — FileStore protocol over OneDrive (Microsoft 365).

Implements the shared ``FileStore`` protocol (read_bytes / write_bytes /
list_files / list_folders / exists / makedirs / move / delete /
download_to_temp) on top of Microsoft Graph ``me/drive`` using the canonical
``msgraph-sdk-python`` + ``azure-identity`` stack (lazily imported).

The msgraph SDK is fully async; the FileStore protocol is synchronous, so the
async calls are bridged via ``_run`` (see ``_graph_base``).
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Optional

from ._graph_base import (
    _download_content,
    _drive_root,
    _folder_body,
    _move_body,
    _item_id_for_path,
    _list_children,
    _run,
    _upload_content,
    build_graph_client,
)
from .base import FileStore


class OneDriveFileStore(FileStore):
    """FileStore over OneDrive via Microsoft Graph."""

    def __init__(
        self,
        *,
        token_credential: Any = None,
        client: Any = None,
        scopes: Optional[list[str]] = None,
        base_folder: str = "",
        user_id: str = "",
    ) -> None:
        self._client = None
        self._token_credential = token_credential
        self._provided_client = client
        self._scopes = scopes
        self._base_folder = (base_folder or "").strip("/")
        # Empty -> /me/drive, which needs a DELEGATED token. A client-credentials
        # deployment must name the mailbox owner: /users/{upn|id}/drive.
        self._user_id = (user_id or "").strip()

    def _drive(self) -> Any:
        if self._client is None:
            self._client = build_graph_client(
                token_credential=self._token_credential,
                client=self._provided_client,
                scopes=self._scopes,
            )
        return _drive_root(self._client, site_id=None, user_id=self._user_id or None)

    def _resolve(self, path: str) -> str:
        """Join base folder to the provider-relative path."""
        parts = [p for p in path.split("/") if p]
        if self._base_folder:
            return "/".join([self._base_folder, *parts])
        return "/".join(parts)

    # ── Core FileStore API ──────────────────────────────────────────────────

    def read_bytes(self, path: str) -> bytes:
        return _download_content(self._drive(), self._resolve(path))

    def write_bytes(self, path: str, data: bytes) -> None:
        _upload_content(self._drive(), self._resolve(path), data)

    def list_files(self, path: str = "", pattern: str = "*",
                   recursive: bool = False) -> list[dict]:
        import fnmatch
        rel = self._resolve(path)
        nodes = _list_children(self._drive(), rel)
        out = [n for n in nodes if not n.get("is_dir")]
        if pattern != "*":
            out = [n for n in out if fnmatch.fnmatch(n["name"], pattern)]
        if recursive:
            nested = []
            for n in list(_list_children(self._drive(), rel)):
                if n.get("is_dir"):
                    sub = self.list_files(n["path"], pattern, True)
                    nested.extend(sub)
            out.extend(nested)
        return out

    def list_folders(self, path: str = "") -> list[dict]:
        rel = self._resolve(path)
        return [n for n in _list_children(self._drive(), rel)
                if n.get("is_dir")]

    def exists(self, path: str) -> bool:
        return _item_id_for_path(self._drive(), self._resolve(path)) is not None

    def makedirs(self, path: str) -> None:
        rel = self._resolve(path)
        parts = [p for p in rel.split("/") if p]
        current = self._drive()
        for seg in parts:
            children = _run(current.children.get())
            item = next((c for c in (children.value or []) if c.name == seg), None)
            if item is None:
                created = _run(current.children.post(body=_folder_body(seg)))
                current = current.children.by_drive_item_id(created.id)
            else:
                current = current.children.by_drive_item_id(item.id)

    def move(self, src_path: str, dst_folder: str) -> str:
        """Move a file into a destination folder (drive-relative). Returns new path.

        Graph moves a drive item by PATCHing the SOURCE item with a
        ``parentReference`` pointing at the destination folder. The previous
        implementation patched the destination folder with a parentReference
        pointing at itself — the source file was never moved.
        """
        rel_src = self._resolve(src_path)
        rel_dst = self._resolve(dst_folder)
        item_id = _item_id_for_path(self._drive(), rel_src)
        if item_id is None:
            raise FileNotFoundError(rel_src)
        dest_id = _item_id_for_path(self._drive(), rel_dst)
        if dest_id is None:
            self.makedirs(dst_folder)
            dest_id = _item_id_for_path(self._drive(), rel_dst)
        # PATCH the SOURCE item with the destination's parentReference.
        source = self._drive().items.by_drive_item_id(item_id)
        _run(source.patch(body=_move_body(dest_id)))
        return rel_dst + "/" + rel_src.rsplit("/", 1)[-1]

    def delete(self, path: str) -> None:
        rel = self._resolve(path)
        item_id = _item_id_for_path(self._drive(), rel)
        if item_id is None:
            return
        _run(self._drive().items.by_drive_item_id(item_id).delete())

    def download_to_temp(self, path: str) -> Path:
        data = self.read_bytes(path)
        suffix = Path(path).suffix or ".bin"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        tmp.write(data)
        tmp.close()
        return Path(tmp.name)


__all__ = ["OneDriveFileStore"]