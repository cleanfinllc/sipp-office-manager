"""GDriveFileStore — reads/writes My Drive → configured base folder via Google Drive API."""
from __future__ import annotations
import fnmatch
import io
import structlog
import os
import tempfile
from pathlib import Path

from .base import FileStore

logger = structlog.get_logger(__name__)

FOLDER_MIME = "application/vnd.google-apps.folder"


def _q_escape(value: str) -> str:
    """Escape a literal for a Drive ``q`` string: backslash first, then quote.

    A name like ``Kim's Tree Service`` otherwise closes the quoted literal early
    and Drive answers 400 "Invalid Value".
    """
    return value.replace("\\", "\\\\").replace("'", "\\'")


class GDriveFileStore(FileStore):
    """
    FileStore implementation backed by a Google Drive folder (My Drive or Shared Drive).

    base_folder_name: the top-level folder that  maps to (configured via storage.json).
    base_folder_id:   (optional) known Drive file ID for the base folder —
                      skips the name-based search and works reliably with shared drives.
    All provider-relative paths navigate from that folder downward.

    Authentication uses google.auth.default() — in Cloud Run this is the
    attached service account; locally it uses GOOGLE_APPLICATION_CREDENTIALS
    (the sipp-runner-key.json downloaded during setup).
    """

    def __init__(self, base_folder_name: str = "", base_folder_id: str | None = None):
        self._base_name = base_folder_name
        self._svc = self._build_service()
        self._id_cache: dict[str, str] = {}     # rel_path → folder_id
        self._file_parent_cache: dict[str, str] = {}  # file_id → parent_folder_id
        self._drive_id: str | None = None        # set if base is a Shared Drive root

        if base_folder_id:
            base_id = base_folder_id
            # Detect whether this ID is a Shared Drive root (vs a regular folder).
            # Shared Drive: drives.get() succeeds.  Regular folder: raises HttpError.
            self._drive_id = self._detect_shared_drive(base_folder_id)
        else:
            base_id = self._find_folder(base_folder_name)
        if not base_id:
            raise RuntimeError(
                f"Google Drive folder '{base_folder_name}' not found. "
                "Ensure the service account has been granted access to it. "
                "If the folder is in a shared drive, set gdrive_base_folder_id in storage.json."
            )
        self._id_cache[""] = base_id             # "" = root of the store

        # Diagnose SA visibility — log root folder listing for debugging
        try:
            root_folders = self._list_children(base_id, folders_only=True)
            names = [f["name"] for f in root_folders[:20]]
            logger.debug(
                "GDrive init: base='%s' id=%s shared_drive=%s "
                "visible_root_folders(%d): %s",
                base_folder_name, base_id, bool(self._drive_id),
                len(root_folders), names,
            )
        except Exception as e:
            logger.warning("GDrive init: could not list root folders: %s", e)

    # ── Internal Drive helpers ────────────────────────────────────────────────

    def _detect_shared_drive(self, folder_id: str) -> str | None:
        """Return folder_id if it is a Shared Drive root, else None."""
        try:
            self._svc.drives().get(driveId=folder_id).execute()
            return folder_id          # it IS a Shared Drive
        except Exception:
            return None               # regular folder

    def _list_kwargs(self) -> dict:
        """
        Return the corpora/driveId kwargs appropriate for this store.

        Shared Drive root  → corpora="drive", driveId=<id>  (most reliable)
        My Drive folder    → corpora="allDrives"             (works across drives)
        """
        if self._drive_id:
            kwargs: dict = {
                "supportsAllDrives": True,
                "includeItemsFromAllDrives": True,
                "corpora": "drive",
                "driveId": self._drive_id,
            }
        else:
            kwargs = {
                "supportsAllDrives": True,
                "includeItemsFromAllDrives": True,
                "corpora": "allDrives",
            }
        return kwargs

    def _build_service(self):
        from googleapiclient.discovery import build
        from google.auth.transport.requests import Request

        repo_root      = Path(__file__).parent.parent.parent.parent
        sa_key_env     = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        sa_key_default = repo_root / "credentials" / "sipp-runner-key.json"

        # Domain-wide delegation first when enabled: the SA impersonates a real
        # user, so it borrows that user's Drive quota and the storageQuotaExceeded
        # problem below does not apply. No token file is involved.
        from core.google_delegation import (
            delegated_credentials,
            delegation_error_hint,
            is_drive_delegation_enabled,
        )
        if is_drive_delegation_enabled():
            try:
                creds = delegated_credentials(
                    # 'drive' (not drive.file): folders and PDFs are pre-existing
                    ["https://www.googleapis.com/auth/drive"], "drive",
                )
                return build("drive", "v3", credentials=creds, cache_discovery=False)
            except Exception as exc:
                raise RuntimeError(delegation_error_hint("drive", exc)) from exc

        # Otherwise OAuth user tokens are tried first — a *non-impersonating*
        # service account has no Drive storage quota and fails with
        # storageQuotaExceeded on uploads.
        #
        # Priority:
        #   1. GDRIVE_OAUTH_TOKEN_FILE  — agent-specific OAuth token (set by each agent)
        #   2. GOOGLE_APPLICATION_CREDENTIALS — explicit SA key (read-only ops / shared drives)
        #   3. credentials/sipp-runner-key.json — local dev SA key (shared drives only)
        #   4. google.auth.default() — Cloud Run attached SA (shared drives only)

        oauth_token_env  = os.getenv("GDRIVE_OAUTH_TOKEN_FILE")

        def _load_oauth(path: str | Path):
            from google.oauth2.credentials import Credentials
            creds = Credentials.from_authorized_user_file(str(path))
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
            return creds

        def _load_sa(path: str | Path):
            from google.oauth2 import service_account
            return service_account.Credentials.from_service_account_file(
                str(path),
                # 'drive' scope required: SA reads/writes pre-existing shared files (drive.file is app-created only)
                scopes=["https://www.googleapis.com/auth/drive"],
            )

        if oauth_token_env and Path(oauth_token_env).exists():
            creds = _load_oauth(oauth_token_env)
        else:
            # Everything below is a NON-impersonating service account, which
            # has no Drive storage quota: reads and shared-drive writes work,
            # My Drive uploads fail with storageQuotaExceeded. Until
            # 2026-08-17 credentials/gdrive-token.json sat here as an OAuth
            # fallback and quietly covered that; retiring it (Drive moved to
            # domain-wide delegation) left a tenant with delegation DISABLED
            # falling straight through to this path. Say so — the API error
            # names a quota, not a credential, so the cause is not guessable
            # from the failure.
            logger.warning(
                "Drive is using a non-impersonating service account: reads and "
                "shared-drive writes work, but My Drive uploads will fail with "
                "storageQuotaExceeded. Enable domain-wide delegation "
                "(tenant.json gmail_auth=\"service_account\") or set "
                "GDRIVE_OAUTH_TOKEN_FILE."
            )
            if sa_key_env and Path(sa_key_env).exists():
                creds = _load_sa(sa_key_env)
            elif sa_key_default.exists():
                creds = _load_sa(sa_key_default)
            else:
                import google.auth
                creds, _ = google.auth.default(
                    # 'drive' scope required: SA reads/writes pre-existing shared files (drive.file is app-created only)
                    scopes=["https://www.googleapis.com/auth/drive"]
                )

        return build("drive", "v3", credentials=creds, cache_discovery=False)

    def _find_folder(self, name: str, parent_id: str | None = None) -> str | None:
        """
        Return the Drive file ID for a folder with the given name, or None.

        Strategy: try a name-based query first (fast, one round-trip).  If the
        Drive API returns nothing — which happens for files in other users' My
        Drive that have been shared with this SA — fall back to enumerating all
        children of the parent and matching by name.  Enumeration always works
        because it uses the parent-ID filter, not the search index.
        """
        q = f"name='{_q_escape(name)}' and mimeType='{FOLDER_MIME}' and trashed=false"
        if parent_id:
            q += f" and '{parent_id}' in parents"
        resp = self._svc.files().list(
            q=q, fields="files(id)", pageSize=5,
            **self._list_kwargs(),
        ).execute()
        files = resp.get("files", [])
        if files:
            return files[0]["id"]

        # Name-query missed (shared personal-Drive limitation) — enumerate and match
        if parent_id:
            children = self._list_children(parent_id, folders_only=True)
            for child in children:
                if child["name"] == name:
                    return child["id"]

        return None

    def _resolve(self, rel_path: str) -> str | None:
        """
        Walk rel_path from the base folder, returning the final folder ID.
        Results are cached — folder structure is stable within a run.
        """
        if rel_path in self._id_cache:
            return self._id_cache[rel_path]

        parts = [p for p in rel_path.split("/") if p]
        current_id = self._id_cache[""]
        accumulated = ""

        for part in parts:
            accumulated = f"{accumulated}/{part}".lstrip("/")
            if accumulated in self._id_cache:
                current_id = self._id_cache[accumulated]
                continue
            folder_id = self._find_folder(part, parent_id=current_id)
            if folder_id is None:
                return None
            self._id_cache[accumulated] = folder_id
            current_id = folder_id

        return current_id

    def _resolve_or_raise(self, rel_path: str) -> str:
        folder_id = self._resolve(rel_path)
        if not folder_id:
            raise FileNotFoundError(f"Drive folder not found: {self._base_name}/{rel_path}")
        return folder_id

    def _list_children(self, folder_id: str, files_only: bool = False, folders_only: bool = False,
                       modified_after: str | None = None) -> list[dict]:
        """List direct children of a folder, returning Drive file metadata dicts.

        modified_after: ISO-8601 timestamp (e.g. '2026-02-26T00:00:00Z'). When set,
        only files modified after this time are returned (folders are always
        included so the caller can recurse into them).
        """
        q = f"'{folder_id}' in parents and trashed=false"
        if files_only:
            q += f" and mimeType!='{FOLDER_MIME}'"
            if modified_after:
                q += f" and modifiedTime > '{modified_after}'"
        elif folders_only:
            q += f" and mimeType='{FOLDER_MIME}'"
        elif modified_after:
            # Want folders for traversal AND recent files only
            q += f" and (mimeType='{FOLDER_MIME}' or modifiedTime > '{modified_after}')"
        results, page_token = [], None
        while True:
            resp = self._svc.files().list(
                q=q,
                fields="nextPageToken,files(id,name,mimeType,size,modifiedTime,parents)",
                pageSize=1000,
                pageToken=page_token,
                **self._list_kwargs(),
            ).execute()
            results.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return results

    def _get_file_id(self, path: str) -> str | None:
        """Return the file ID for a file at the given provider-relative path."""
        folder_path = "/".join(path.split("/")[:-1])
        name = path.split("/")[-1]
        folder_id = self._resolve(folder_path or "")
        if not folder_id:
            return None
        q = f"'{folder_id}' in parents and name='{_q_escape(name)}' and mimeType!='{FOLDER_MIME}' and trashed=false"
        resp = self._svc.files().list(
            q=q, fields="files(id,parents)", pageSize=2,
            **self._list_kwargs(),
        ).execute()
        files = resp.get("files", [])
        if not files:
            return None
        file_id = files[0]["id"]
        self._file_parent_cache[file_id] = folder_id
        return file_id

    # ── Core read / write ─────────────────────────────────────────────────────

    def read_bytes(self, path: str) -> bytes:
        from googleapiclient.http import MediaIoBaseDownload
        file_id = self._get_file_id(path)
        if not file_id:
            raise FileNotFoundError(f"File not found in Drive: {path}")
        buf = io.BytesIO()
        request = self._svc.files().get_media(fileId=file_id, supportsAllDrives=True)
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    def write_bytes(self, path: str, data: bytes) -> None:
        from googleapiclient.http import MediaIoBaseUpload
        folder_path = "/".join(path.split("/")[:-1])
        name = path.split("/")[-1]

        # Ensure parent folder exists
        if folder_path:
            self.makedirs(folder_path)
        folder_id = self._resolve(folder_path or "")

        # Detect mime type from extension
        suffix = Path(name).suffix.lower()
        mime_map = {
            ".pdf": "application/pdf",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".csv": "text/csv",
            ".json": "application/json",
            ".txt": "text/plain",
        }
        mime = mime_map.get(suffix, "application/octet-stream")

        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=False)

        # Update if exists, create if not
        existing_id = self._get_file_id(path)
        if existing_id:
            self._svc.files().update(
                fileId=existing_id, media_body=media, supportsAllDrives=True,
            ).execute()
        else:
            self._svc.files().create(
                body={"name": name, "parents": [folder_id]},
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            ).execute()

    # ── Directory operations ──────────────────────────────────────────────────

    def list_files(self, path: str, pattern: str = "*", recursive: bool = False,
                   modified_after: str | None = None) -> list[dict]:
        folder_id = self._resolve_or_raise(path)
        if recursive:
            return self._list_files_recursive(path, folder_id, pattern, modified_after)
        children = self._list_children(folder_id, files_only=True, modified_after=modified_after)
        results = []
        for f in children:
            if not fnmatch.fnmatch(f["name"], pattern):
                continue
            rel = f"{path}/{f['name']}" if path else f["name"]
            results.append({
                "name":     f["name"],
                "path":     rel,
                "size":     int(f.get("size", 0)),
                "modified": f.get("modifiedTime", ""),
            })
        return results

    def _list_files_recursive(self, base_path: str, folder_id: str, pattern: str,
                              modified_after: str | None = None) -> list[dict]:
        """BFS traversal — returns all matching files under folder_id.

        modified_after: ISO-8601 timestamp. Files older than this are filtered out
        at the Drive API level (folders are still traversed regardless of age).
        """
        results = []
        queue = [(base_path, folder_id)]
        while queue:
            cur_path, cur_id = queue.pop(0)
            # Pass modified_after so the Drive API filters files server-side
            children = self._list_children(cur_id, modified_after=modified_after)
            for f in children:
                rel = f"{cur_path}/{f['name']}" if cur_path else f["name"]
                if f.get("mimeType") == FOLDER_MIME:
                    self._id_cache[rel] = f["id"]
                    queue.append((rel, f["id"]))
                elif fnmatch.fnmatch(f["name"], pattern):
                    results.append({
                        "name":     f["name"],
                        "path":     rel,
                        "size":     int(f.get("size", 0)),
                        "modified": f.get("modifiedTime", ""),
                    })
        return results

    def list_folders(self, path: str) -> list[dict]:
        folder_id = self._resolve_or_raise(path)
        children = self._list_children(folder_id, folders_only=True)
        results = []
        for f in children:
            rel = f"{path}/{f['name']}" if path else f["name"]
            # Cache the folder ID we just discovered
            self._id_cache[rel] = f["id"]
            results.append({"name": f["name"], "path": rel})
        return results

    def exists(self, path: str) -> bool:
        # Check as folder first, then as file
        if self._resolve(path) is not None:
            return True
        return self._get_file_id(path) is not None

    def makedirs(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        current_id = self._id_cache[""]
        accumulated = ""
        for part in parts:
            accumulated = f"{accumulated}/{part}".lstrip("/")
            if accumulated in self._id_cache:
                current_id = self._id_cache[accumulated]
                continue
            folder_id = self._find_folder(part, parent_id=current_id)
            if not folder_id:
                resp = self._svc.files().create(
                    body={"name": part, "mimeType": FOLDER_MIME, "parents": [current_id]},
                    fields="id",
                    supportsAllDrives=True,
                ).execute()
                folder_id = resp["id"]
            self._id_cache[accumulated] = folder_id
            current_id = folder_id

    def move(self, src_path: str, dst_folder: str) -> str:
        file_id = self._get_file_id(src_path)
        if not file_id:
            raise FileNotFoundError(f"File not found in Drive: {src_path}")

        self.makedirs(dst_folder)
        new_parent_id = self._resolve(dst_folder)

        # Use cached parent if available; otherwise ask Drive for the file's current parents
        old_parent_id = self._file_parent_cache.get(file_id)
        if not old_parent_id:
            try:
                meta = self._svc.files().get(
                    fileId=file_id,
                    fields="parents",
                    supportsAllDrives=True,
                ).execute()
                parents = meta.get("parents") or []
                old_parent_id = parents[0] if parents else None
            except Exception as e:
                logger.warning("Could not fetch parents for file %s: %s", file_id, e)

        update_kwargs = {"addParents": new_parent_id, "fields": "id", "supportsAllDrives": True}
        if old_parent_id:
            update_kwargs["removeParents"] = old_parent_id
        else:
            logger.warning("move(): no old parent found for %s; file may appear in multiple folders", src_path)

        self._svc.files().update(fileId=file_id, **update_kwargs).execute()
        # Update cache
        self._file_parent_cache[file_id] = new_parent_id
        name = src_path.split("/")[-1]
        return f"{dst_folder}/{name}"

    def delete(self, path: str) -> None:
        file_id = self._get_file_id(path)
        if not file_id:
            raise FileNotFoundError(f"File not found in Drive: {path}")
        self._svc.files().delete(fileId=file_id, supportsAllDrives=True).execute()

    # ── download_to_temp: always copies to /tmp ───────────────────────────────

    def download_to_temp(self, path: str) -> Path:
        """Download Drive file to a local temp file for PyMuPDF / pdfplumber."""
        data = self.read_bytes(path)
        suffix = Path(path).suffix or ".bin"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        tmp.write(data)
        tmp.close()
        return Path(tmp.name)
