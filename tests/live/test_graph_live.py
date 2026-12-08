"""Live Microsoft Graph validation (W4). Gated by GRAPH_LIVE; skips cleanly."""
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# NOT opt-in — runs whenever app-only Graph credentials are present
# (.env.graph.local is loaded automatically), and skips naming what is missing.
from tests.capabilities import graph_reason               # noqa: E402

_SKIP = graph_reason()
pytestmark = pytest.mark.skipif(
    bool(_SKIP),
    reason=_SKIP or "graph credentials present",
)
TEST_ROOT = os.environ.get("TEST_GRAPH_ROOT", "GraphLive")


@pytest.fixture(scope="module")
def store():
    """The drive under test, addressed the only way the credential allows.

    `/me/drive` needs a DELEGATED (user) token. With client-credentials —
    AZURE_CLIENT_ID + AZURE_CLIENT_SECRET, no signed-in user — Graph answers
    `400 /me request is only valid with delegated authentication flow` no
    matter which permissions were granted. So an app-only run must name the
    drive:

        TEST_GRAPH_USER=someone@tenant.com   -> /users/{upn}/drive   (Files.ReadWrite.All)
        TEST_GRAPH_SITE_ID=<site-id>         -> /sites/{id}/drive    (Sites.ReadWrite.All)
        neither                              -> /me/drive            (delegated, e.g. az login)
    """
    try:
        import msgraph  # noqa: F401
        from azure.identity import DefaultAzureCredential
    except ImportError as exc:
        pytest.skip(f"msgraph-sdk / azure-identity not installed: {exc}")

    cred = DefaultAzureCredential()
    site_id = os.environ.get("TEST_GRAPH_SITE_ID", "").strip()
    user_id = os.environ.get("TEST_GRAPH_USER", "").strip()

    if site_id:
        from core.providers.storage.sharepoint import SharePointFileStore
        s = SharePointFileStore(site_id=site_id, token_credential=cred)
    else:
        from core.providers.storage.onedrive import OneDriveFileStore
        s = OneDriveFileStore(token_credential=cred, user_id=user_id)

    yield s
    try:
        s.delete(TEST_ROOT)
    except Exception:
        pass


def test_exists_true_for_real_item(store):
    store.makedirs(f"{TEST_ROOT}/probe")
    store.write_bytes(f"{TEST_ROOT}/probe/file.txt", b"x")
    assert store.exists(f"{TEST_ROOT}/probe/file.txt") is True
    assert store.exists(f"{TEST_ROOT}/probe/missing.txt") is False


def test_move_relocates_and_source_reads_missing(store):
    store.makedirs(f"{TEST_ROOT}/move-src")
    store.makedirs(f"{TEST_ROOT}/move-dst")
    store.write_bytes(f"{TEST_ROOT}/move-src/item.txt", b"payload")
    new_path = store.move(f"{TEST_ROOT}/move-src/item.txt", f"{TEST_ROOT}/move-dst")
    assert new_path.endswith(".txt")
    assert store.exists(f"{TEST_ROOT}/move-src/item.txt") is False
    assert store.read_bytes(new_path) == b"payload"


def test_upload_download_roundtrip_byte_identical(store):
    data = os.urandom(2048)
    store.makedirs(f"{TEST_ROOT}/roundtrip")
    store.write_bytes(f"{TEST_ROOT}/roundtrip/blob.bin", data)
    assert store.read_bytes(f"{TEST_ROOT}/roundtrip/blob.bin") == data


def test_makedirs_creates_nested_folders(store):
    store.makedirs(f"{TEST_ROOT}/a/b/c")
    assert store.exists(f"{TEST_ROOT}/a/b/c") is True


def test_pagination_past_one_page(store):
    store.makedirs(f"{TEST_ROOT}/page")
    for i in range(60):
        store.write_bytes(f"{TEST_ROOT}/page/f{i:03d}.txt", b"")
    listed = store.list_files(f"{TEST_ROOT}/page")
    assert len(listed) >= 60