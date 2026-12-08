"""Unit tests for S3FileStore — uses mocked s3fs, no real AWS credentials needed."""
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.providers.storage.s3 import S3FileStore


@pytest.fixture
def store():
    with patch("s3fs.S3FileSystem"):
        s = S3FileStore(bucket="test-bucket", prefix="files")
        yield s


def test_path_helpers(store):
    assert store._full("Invoices/a.pdf") == "test-bucket/files/Invoices/a.pdf"
    assert store._full("") == "test-bucket/files"
    assert store._rel("test-bucket/files/Invoices/a.pdf") == "Invoices/a.pdf"
    assert store._rel("test-bucket/Invoices/a.pdf") == "Invoices/a.pdf"


def test_list_files_basic(store):
    store._fs.ls.return_value = [
        {"name": "test-bucket/files/Invoices/inv001.pdf", "type": "file",
         "size": 1024, "LastModified": datetime(2026, 5, 1, tzinfo=timezone.utc)},
        {"name": "test-bucket/files/Invoices/report.xlsx", "type": "file",
         "size": 2048, "LastModified": datetime(2026, 4, 1, tzinfo=timezone.utc)},
        {"name": "test-bucket/files/Invoices/Inbox", "type": "directory",
         "size": 0, "LastModified": None},
    ]
    results = store.list_files("Invoices")
    assert len(results) == 2
    assert {r["name"] for r in results} == {"inv001.pdf", "report.xlsx"}
    assert all("path" in r and "size" in r and "modified" in r for r in results)


def test_list_files_pattern(store):
    store._fs.ls.return_value = [
        {"name": "test-bucket/files/Invoices/inv001.pdf", "type": "file",
         "size": 100, "LastModified": datetime(2026, 5, 1, tzinfo=timezone.utc)},
        {"name": "test-bucket/files/Invoices/report.xlsx", "type": "file",
         "size": 200, "LastModified": datetime(2026, 5, 1, tzinfo=timezone.utc)},
    ]
    results = store.list_files("Invoices", pattern="*.pdf")
    assert len(results) == 1
    assert results[0]["name"] == "inv001.pdf"


def test_list_files_modified_after(store):
    store._fs.ls.return_value = [
        {"name": "test-bucket/files/Invoices/old.pdf", "type": "file",
         "size": 100, "LastModified": datetime(2026, 3, 1, tzinfo=timezone.utc)},
        {"name": "test-bucket/files/Invoices/new.pdf", "type": "file",
         "size": 200, "LastModified": datetime(2026, 5, 1, tzinfo=timezone.utc)},
    ]
    results = store.list_files("Invoices", modified_after="2026-04-01T00:00:00+00:00")
    assert len(results) == 1
    assert results[0]["name"] == "new.pdf"


def test_list_files_recursive(store):
    store._fs.find.return_value = {
        "test-bucket/files/Invoices/VendorA/inv001.pdf": {
            "name": "test-bucket/files/Invoices/VendorA/inv001.pdf",
            "type": "file", "size": 100,
            "LastModified": datetime(2026, 5, 1, tzinfo=timezone.utc),
        }
    }
    results = store.list_files("Invoices", recursive=True)
    assert len(results) == 1
    assert results[0]["path"] == "Invoices/VendorA/inv001.pdf"


def test_list_folders(store):
    store._fs.ls.return_value = [
        {"name": "test-bucket/files/Invoices/Inbox", "type": "directory"},
        {"name": "test-bucket/files/Invoices/Archive", "type": "directory"},
        {"name": "test-bucket/files/Invoices/file.pdf", "type": "file"},
    ]
    folders = store.list_folders("Invoices")
    assert len(folders) == 2
    assert {f["name"] for f in folders} == {"Inbox", "Archive"}


def test_move(store):
    store._fs.mv.return_value = None
    result = store.move("Invoices/inv001.pdf", "Archive")
    assert result == "Archive/inv001.pdf"
    store._fs.mv.assert_called_once_with(
        "test-bucket/files/Invoices/inv001.pdf",
        "test-bucket/files/Archive/inv001.pdf",
    )


def test_makedirs_is_noop(store):
    store.makedirs("any/path")  # must not raise


def test_exists(store):
    store._fs.exists.return_value = True
    assert store.exists("Invoices/file.pdf") is True
    store._fs.exists.return_value = False
    assert store.exists("Invoices/missing.pdf") is False


def test_read_write_bytes(store):
    store._fs.exists.return_value = True
    mock_file = MagicMock()
    mock_file.__enter__ = lambda s: s
    mock_file.__exit__ = MagicMock(return_value=False)
    mock_file.read.return_value = b"hello"
    store._fs.open.return_value = mock_file
    assert store.read_bytes("file.pdf") == b"hello"


def test_delete(store):
    store._fs.exists.return_value = True
    store.delete("Invoices/old.pdf")
    store._fs.rm.assert_called_once_with("test-bucket/files/Invoices/old.pdf")


def test_download_to_temp(store, tmp_path):
    store._fs.exists.return_value = True
    mock_file = MagicMock()
    mock_file.__enter__ = lambda s: s
    mock_file.__exit__ = MagicMock(return_value=False)
    mock_file.read.return_value = b"pdf content"
    store._fs.open.return_value = mock_file
    result = store.download_to_temp("doc.pdf")
    assert isinstance(result, Path)
    assert result.suffix == ".pdf"