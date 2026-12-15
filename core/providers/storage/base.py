"""Abstract base class for file storage providers (local  vs Google Drive)."""
from __future__ import annotations
from abc import ABC, abstractmethod
from pathlib import Path
import json
import tempfile

class FileStore(ABC):
    """
    Uniform interface for file operations across environments.

    Local:  reads/writes  via the OS ( is the configured folder root).
    Cloud:  reads/writes My Drive → configured base folder via Google Drive API.

    All paths are relative to the storage root using forward slashes,
    e.g. "Invoices/OM - Entity 1 - Heliodyne/invoice.pdf".
    """

    # ── Core read / write ─────────────────────────────────────────────────────

    @abstractmethod
    def read_bytes(self, path: str) -> bytes:
        """Read a file and return its binary content."""

    @abstractmethod
    def write_bytes(self, path: str, data: bytes) -> None:
        """Write binary data to a file, creating parent folders as needed."""

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        return self.read_bytes(path).decode(encoding)

    def write_text(self, path: str, text: str, encoding: str = "utf-8") -> None:
        self.write_bytes(path, text.encode(encoding))

    def read_json(self, path: str) -> dict | list:
        return json.loads(self.read_text(path))

    def write_json(self, path: str, data: dict | list, indent: int = 2) -> None:
        self.write_text(path, json.dumps(data, indent=indent, ensure_ascii=False))

    # ── Directory operations ──────────────────────────────────────────────────

    @abstractmethod
    def list_files(self, path: str, pattern: str = "*", recursive: bool = False) -> list[dict]:
        """
        List files (not folders) in a directory matching a glob pattern.

        Returns list of dicts: {name, path, size, modified}.
        pattern examples: "*.pdf", "*.csv", "*"
        path is the provider-relative path returned in each dict.
        If recursive=True, descends into all subdirectories.
        """

    @abstractmethod
    def list_folders(self, path: str) -> list[dict]:
        """
        List immediate subdirectories of a folder.

        Returns list of dicts: {name, path}.
        """

    @abstractmethod
    def exists(self, path: str) -> bool:
        """Return True if the file or folder exists."""

    @abstractmethod
    def makedirs(self, path: str) -> None:
        """Create a folder hierarchy (no-op if already exists)."""

    @abstractmethod
    def move(self, src_path: str, dst_folder: str) -> str:
        """
        Move a file into a destination folder.

        src_path:   provider-relative path to the file.
        dst_folder: provider-relative path to the target folder.
        Returns the new provider-relative path of the file.
        """

    @abstractmethod
    def delete(self, path: str) -> None:
        """Delete a file (not a folder)."""

    # ── PDF / binary processing helper ────────────────────────────────────────

    def download_to_temp(self, path: str) -> Path:
        """
        Return a local Path to the file content for libraries that need a
        real file path (PyMuPDF fitz.open, pdfplumber.open, openpyxl, etc.).

        Cloud stores download to a NamedTemporaryFile the caller must delete.
        GDriveFileStore: downloads to a system temp file and returns that path.

        Caller is responsible for deleting temp files when done.
        """
        data = self.read_bytes(path)
        suffix = Path(path).suffix or ".bin"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        tmp.write(data)
        tmp.close()
        return Path(tmp.name)
