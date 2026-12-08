"""Unit tests for the platform-agnostic provider layer.

Covers:
  - core/providers/mail      (GmailProvider / MicrosoftProvider / factory,
                              provider-neutral protocol types)
  - core/providers/storage   (FSSpecBridge over an in-memory fsspec fs)
  - core/providers/cloud     (CloudStorage protocol over fsspec memory fs)

Provider SDKs are NOT required — everything is tested with injected fakes or
fsspec's memory filesystem, so this runs on the base install.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── Mail provider ─────────────────────────────────────────────────────────────

# `monkeypatch.setattr`, never a bare assignment: these tests used to rebind
# `factory._tenant_config` permanently (while taking a monkeypatch fixture they
# never used), so the factory stayed pinned to the last stub tenant for the rest
# of the pytest session and every later test inherited it.

def test_mail_factory_gmail_alias(monkeypatch):
    from core.providers.mail import factory, get_mail_provider

    for value in ("gmail", "google"):
        monkeypatch.setattr(factory, "_tenant_config", lambda v=value: {"mail_provider": v})
        p = get_mail_provider(service=MagicMock())
        assert p.name == "gmail"


def test_mail_factory_office365_alias(monkeypatch):
    from core.providers.mail import factory, get_mail_provider

    for value in ("office365", "outlook", "m365", "graph"):
        monkeypatch.setattr(factory, "_tenant_config", lambda v=value: {"mail_provider": v})
        p = get_mail_provider(client=MagicMock())
        assert p.name == "office365"


def test_mail_factory_unknown_config_value_raises(monkeypatch):
    from core.providers.mail import factory, get_mail_provider

    monkeypatch.setattr(factory, "_tenant_config", lambda: {"mail_provider": "nope"})
    with pytest.raises(ValueError):
        get_mail_provider()


def test_mail_factory_defaults_to_gmail(monkeypatch):
    from core.providers.mail import factory, get_mail_provider

    monkeypatch.setattr(factory, "_tenant_config", lambda: {})
    p = get_mail_provider(service=MagicMock())
    assert p.name == "gmail"


def test_the_factory_module_is_left_unstubbed(monkeypatch):
    """Guard on the guards: prove monkeypatch actually unwinds.

    A bare assignment survives the test that made it, and the damage is
    invisible — the suite stays green until some later test builds a provider
    from real config and gets a stub tenant with no mailbox.
    """
    from core.providers.mail import factory

    original = factory._tenant_config
    monkeypatch.setattr(factory, "_tenant_config", lambda: {"mail_provider": "office365"})
    monkeypatch.undo()
    assert factory._tenant_config is original


def test_gmail_provider_maps_message():
    from core.providers.mail.gmail_provider import GmailProvider, _split_addresses

    svc = MagicMock()
    svc.users().messages().list().execute.return_value = {
        "messages": [{"id": "m1"}],
        "nextPageToken": "tok2",
    }
    svc.users().messages().get().execute.return_value = {
        "id": "m1",
        "payload": {"headers": [
            {"name": "From", "value": "A <a@x.com>"},
            {"name": "To", "value": "b@x.com, c@x.com"},
            {"name": "Subject", "value": "Hi"},
            {"name": "Date", "value": "2026-01-01"},
        ]},
    }
    p = GmailProvider(service=svc)
    res = p.fetch_messages(query="from:a@x.com", max_results=10)
    assert len(res.messages) == 1
    m = res.messages[0]
    assert m.subject == "Hi"
    assert m.to == ["b@x.com", "c@x.com"]
    assert res.next_page_token == "tok2"
    assert _split_addresses("x@y.com; z@w.com") == ["x@y.com", "z@w.com"]


def test_gmail_fetch_attachments_decodes():
    import base64
    from core.providers.mail.gmail_provider import GmailProvider

    svc = MagicMock()
    payload = {"mimeType": "multipart/mixed", "parts": [
        {"filename": "inv.pdf", "mimeType": "application/pdf",
         "body": {"attachmentId": "att1"}},
        {"filename": "", "body": {"data": ""}},
    ]}
    svc.users().messages().get().execute.return_value = {"id": "m1", "payload": payload}
    svc.users().messages().attachments().get().execute.return_value = {
        "data": base64.urlsafe_b64encode(b"PDF").decode("ascii"),
    }
    p = GmailProvider(service=svc)
    atts = p.fetch_attachments("m1")
    assert len(atts) == 1
    assert atts[0].filename == "inv.pdf"
    assert atts[0].content == b"PDF"


def test_microsoft_provider_builds_client_lazily():
    from core.providers.mail.microsoft_provider import MicrosoftProvider
    p = MicrosoftProvider(client=MagicMock())
    assert p.name == "office365"
    assert p._get_client() is not None


def test_onedrive_sharepoint_factories():
    from core.providers.storage import onedrive, sharepoint
    od = onedrive.OneDriveFileStore(client=MagicMock())
    sp = sharepoint.SharePointFileStore(site_id="s1", client=MagicMock())
    assert od._base_folder == ""
    assert sp._site_id == "s1"


# ── Storage: FSSpec bridge over in-memory fs ─────────────────────────────────

def _mem_fs():
    from fsspec.implementations.memory import MemoryFileSystem
    return MemoryFileSystem()


def test_fsspec_bridge_roundtrip_and_list():
    from core.providers.storage.fsspec_bridge import FSSpecBridge

    store = FSSpecBridge(backend="local", fs=_mem_fs())
    store.write_bytes("folder/a.txt", b"hello")
    store.write_bytes("folder/b.txt", b"world")
    store.makedirs("folder/sub")
    store.write_bytes("folder/sub/c.txt", b"deep")

    assert store.read_bytes("folder/a.txt") == b"hello"
    assert store.exists("folder/b.txt")
    files = store.list_files("folder", pattern="*.txt")
    assert {f["name"] for f in files} == {"a.txt", "b.txt"}
    rec = store.list_files("folder", recursive=True)
    assert any(f["path"].endswith("sub/c.txt") for f in rec)
    assert [f["name"] for f in store.list_folders("folder")] == ["sub"]

    store.delete("folder/b.txt")
    assert not store.exists("folder/b.txt")


def test_fsspec_bridge_move_and_download_temp():
    from core.providers.storage.fsspec_bridge import FSSpecBridge

    store = FSSpecBridge(backend="local", fs=_mem_fs())
    store.write_bytes("x/source.txt", b"data")
    new_path = store.move("x/source.txt", "y")
    assert new_path.endswith("y/source.txt")
    assert store.exists("y/source.txt")
    tmp = store.download_to_temp("y/source.txt")
    assert Path(tmp).read_bytes() == b"data"
    Path(tmp).unlink()


# ── Cloud backends over fsspec memory ────────────────────────────────────────

def test_cloud_get_put_delete_list():
    from core.providers.cloud import get_cloud_storage

    store = get_cloud_storage("fsspec", backend="local", root="bucket")
    store.put("invoices/1.pdf", b"pdf-bytes")
    store.put("invoices/2.pdf", b"pdf-bytes-2")

    assert store.get("invoices/1.pdf") == b"pdf-bytes"
    assert store.exists("invoices/1.pdf")
    assert "invoices/1.pdf" in store.list("invoices")
    store.delete("invoices/1.pdf")
    assert not store.exists("invoices/1.pdf")


def test_cloud_unknown_provider_raises():
    from core.providers.cloud import get_cloud_storage
    with pytest.raises(ValueError):
        get_cloud_storage("libcloud")


# ── Microsoft Graph storage backends (async fake client) ─────────────────────
#
# The msgraph SDK is fully async. The seam is build_graph_client(client=<fake>):
# passing a fake client short-circuits all SDK/credential resolution, so these
# tests exercise the translation layer with an in-memory fake drive — no
# network, no credentials, no patch() of the SDK constructor.

class _FakeItem:
    def __init__(self, item_id, name, is_dir=False, size=None, content=b""):
        self.id = item_id
        self.name = name
        self.folder = {"id": "folder"} if is_dir else None
        self.file = None if is_dir else {}
        self.size = size
        self.content = content
        self.children = {}  # name -> _FakeItem


class _FakeDrive:
    def __init__(self):
        self._items = {}
        self._counter = 0
        self.root = _FakeItem("root", "root", is_dir=True)
        self._items["root"] = self.root

    def _next_id(self):
        self._counter += 1
        return f"id{self._counter}"

    def _by_id(self, item_id):
        # Graph accepts the literal 'root' as an item id: /drives/{d}/items/root
        return self._items[item_id]

    def _reparent(self, item, dest):
        for parent in self._items.values():
            if parent.children.get(item.name) is item:
                del parent.children[item.name]
                break
        dest.children[item.name] = item

    def _remove(self, item):
        for parent in self._items.values():
            if parent.children.get(item.name) is item:
                del parent.children[item.name]
                break
        self._items.pop(item.id, None)


class _FakeChildrenBuilder:
    def __init__(self, parent_item, drive):
        self._parent = parent_item
        self._drive = drive

    async def get(self):
        return SimpleNamespace(value=list(self._parent.children.values()))

    async def post(self, body):
        # Kiota bodies are typed models, never dicts — a dict raises
        # "'dict' object has no attribute 'serialize'" against the real SDK.
        assert not isinstance(body, dict), (
            "Graph bodies must be msgraph model objects, not dicts")
        name = body.name
        is_dir = body.folder is not None
        item = _FakeItem(self._drive._next_id(), name, is_dir=is_dir)
        self._parent.children[name] = item
        self._drive._items[item.id] = item
        return item

    def by_drive_item_id1(self, item_id):
        """Kiota's real name here — the enclosing path already binds a
        drive_item_id, so the child accessor is suffixed. It also returns a
        REDUCED builder (get + content only), which is why the production code
        must re-address from the drive instead of chaining."""
        return _FakeReducedItemBuilder(self._drive._by_id(item_id))


class _FakeReducedItemBuilder:
    """What `children.by_drive_item_id1()` actually yields: no children, no
    patch, no delete. Faking anything richer here is what let a chained walk
    look workable."""

    def __init__(self, item):
        self._item = item
        self.content = _FakeContentBuilder(item)

    async def get(self):
        return self._item


class _FakeContentBuilder:
    """Mirrors ContentRequestBuilder: get, put, with_url.

    `with_url` is the escape hatch the production code uses to address the
    colon-path form `/items/{parent}:/{name}:/content` — Kiota generates no
    accessor for it, and Graph creates a file by PUTting content there, not by
    POSTing a DriveItem with a `file` facet.
    """

    def __init__(self, item, drive=None):
        self._item = item
        self._drive = drive
        self._new_name = None

    async def get(self):
        return self._item.content

    def with_url(self, raw_url):
        # .../items/{parent-id}:/{name}:/content
        from urllib.parse import unquote
        name = unquote(raw_url.split(":/")[-2].split("/")[-1])
        clone = _FakeContentBuilder(self._item, self._drive)
        clone._new_name = name
        return clone

    async def put(self, data):
        if self._new_name is not None:
            item = _FakeItem(self._drive._next_id(), self._new_name, content=data)
            self._item.children[self._new_name] = item
            self._drive._items[item.id] = item
            return item
        self._item.content = data
        return self._item


class _FakeItemBuilder:
    def __init__(self, item, drive):
        self._item = item
        self._drive = drive
        self.children = _FakeChildrenBuilder(item, drive)
        self.content = _FakeContentBuilder(item, drive)

    async def get(self):
        return self._item

    async def patch(self, body):
        assert not isinstance(body, dict), (
            "Graph bodies must be msgraph model objects, not dicts")
        if getattr(body, "parent_reference", None) is not None:
            dest = self._drive._by_id(body.parent_reference.id)
            self._drive._reparent(self._item, dest)
        return self._item

    async def delete(self):
        self._drive._remove(self._item)


class _FakeItemsBuilder:
    def __init__(self, drive):
        self._drive = drive

    def by_drive_item_id(self, item_id):
        return _FakeItemBuilder(self._drive._by_id(item_id), self._drive)


class _FakeRootBuilder:
    """`drives.by_drive_id(x).root` — get + content ONLY, like the real
    RootRequestBuilder. It deliberately exposes no `children` and no `items`."""

    def __init__(self, drive):
        self._drive = drive
        self.content = _FakeContentBuilder(drive.root)

    async def get(self):
        return self._drive.root


class _FakeDriveBuilder:
    """`drives.by_drive_id(x)` — a DriveItemRequestBuilder: has `items` and
    `root`."""

    def __init__(self, drive):
        self._drive = drive
        self.items = _FakeItemsBuilder(drive)
        self.root = _FakeRootBuilder(drive)


class _FakeSites:
    def __init__(self, drive):
        self._drive = drive
        self._cache = {}

    def by_site_id(self, site_id):
        if site_id not in self._cache:
            self._cache[site_id] = _FakeSite(self._drive, f"drive-{site_id}")
        return self._cache[site_id]


class _FakeDriveRequestBuilder:
    """`me.drive` / `sites.by_site_id(x).drive` — a DriveRequestBuilder.

    Its ENTIRE public surface in msgraph-sdk-python 1.x is `get()`. It has no
    `.root`. The fakes here used to expose one, so seven tests validated a
    shape the real SDK cannot produce, and the OneDrive/SharePoint backends
    could never have worked. Verified against msgraph-sdk 1.61.0:

        DriveRequestBuilder → ['get', 'to_get_request_information', 'with_url']
        DriveItemRequestBuilder (drives.by_drive_id) → [..., 'root', 'items', ...]

    Keep this fake faithful to that. A fake shaped to match the code under test
    proves only that the code matches itself.
    """

    def __init__(self, drive_id):
        self._drive_id = drive_id

    async def get(self):
        return SimpleNamespace(id=self._drive_id)


class _FakeSite:
    def __init__(self, drive, drive_id):
        self.drive = _FakeDriveRequestBuilder(drive_id)


class _FakeDrives:
    """`client.drives` — by_drive_id() yields the builder that owns `.root`."""

    def __init__(self, drive):
        self._drive = drive

    def by_drive_id(self, drive_id):
        return _FakeDriveBuilder(self._drive)


class _FakeUsers:
    def __init__(self):
        self._cache = {}

    def by_user_id(self, user_id):
        if user_id not in self._cache:
            self._cache[user_id] = SimpleNamespace(
                drive=_FakeDriveRequestBuilder(f"drive-user-{user_id}"))
        return self._cache[user_id]


class _FakeGraphClient:
    def __init__(self, drive):
        self._drive = drive
        self.me = SimpleNamespace(drive=_FakeDriveRequestBuilder("drive-me"))
        self.sites = _FakeSites(drive)
        self.users = _FakeUsers()
        self.drives = _FakeDrives(drive)


def _make_store(backend, **kwargs):
    from core.providers.storage.onedrive import OneDriveFileStore
    from core.providers.storage.sharepoint import SharePointFileStore
    drive = _FakeDrive()
    client = _FakeGraphClient(drive)
    if backend == "onedrive":
        return OneDriveFileStore(client=client, **kwargs), drive
    return SharePointFileStore(site_id="s1", client=client, **kwargs), drive


@pytest.mark.parametrize("backend", ["onedrive", "sharepoint"])
def test_graph_roundtrip_list_exists(backend):
    store, drive = _make_store(backend)
    store.write_bytes("folder/a.txt", b"hello")
    store.write_bytes("folder/b.txt", b"world")
    assert store.read_bytes("folder/a.txt") == b"hello"
    assert store.exists("folder/b.txt")
    assert not store.exists("folder/missing.txt")
    files = store.list_files("folder")
    assert {f["name"] for f in files} == {"a.txt", "b.txt"}
    assert [f["name"] for f in store.list_folders("folder")] == []


@pytest.mark.parametrize("backend", ["onedrive", "sharepoint"])
def test_graph_move_patches_source_item(backend):
    store, drive = _make_store(backend)
    store.write_bytes("src/file.txt", b"data")
    store.makedirs("dst")
    new_path = store.move("src/file.txt", "dst")
    assert new_path.endswith("dst/file.txt")
    # The source item was reparented under dst — the file is now readable there.
    assert store.exists("dst/file.txt")
    assert store.read_bytes("dst/file.txt") == b"data"
    assert not store.exists("src/file.txt")


def test_graph_item_id_for_path_returns_real_id():
    from core.providers.storage._graph_base import _item_id_for_path
    store, drive = _make_store("onedrive")
    store.write_bytes("folder/a.txt", b"x")
    # The leaf id must be the drive-item id, not a request-builder id.
    item_id = _item_id_for_path(store._drive(), "folder/a.txt")
    assert item_id is not None
    assert item_id in drive._items


def test_graph_body_models_do_not_require_the_sdk(monkeypatch):
    """`requirements-graph.txt`: the package must import and its storage tests
    must run WITHOUT msgraph — the injected fakes need no SDK. The two body
    builders imported the models eagerly, which is what made the five
    round-trip tests need the optional extra to pass."""
    monkeypatch.setitem(sys.modules, "msgraph", None)   # force ImportError
    from core.providers.storage import _graph_base

    folder = _graph_base._folder_body("x")
    assert not isinstance(folder, dict), "a dict body is what Kiota rejects"
    assert folder.name == "x"
    assert folder.folder is not None
    assert folder.additional_data["@microsoft.graph.conflictBehavior"] == "replace"

    move = _graph_base._move_body("item-1", "renamed.txt")
    assert not isinstance(move, dict)
    assert move.parent_reference.id == "item-1"
    assert move.name == "renamed.txt"


def _resolved_drive_ids(client, monkeypatch):
    """Record which drive id each `drives.by_drive_id()` call asked for."""
    seen = []
    real = client.drives.by_drive_id

    def spy(drive_id):
        seen.append(drive_id)
        return real(drive_id)

    client.drives.by_drive_id = spy
    return seen


def test_graph_sharepoint_routes_via_sites_drive(monkeypatch):
    """Routing is now observable as *which drive id was resolved*, not as an
    attribute identity — `.root` hangs off drives.by_drive_id(), so the old
    `is client.sites…drive.root` assertion was checking a shape the SDK does
    not have."""
    from core.providers.storage._graph_base import _DRIVE_ID_CACHE
    from core.providers.storage.sharepoint import SharePointFileStore
    _DRIVE_ID_CACHE.clear()
    client = _FakeGraphClient(_FakeDrive())
    seen = _resolved_drive_ids(client, monkeypatch)
    SharePointFileStore(site_id="s1", client=client)._drive()
    assert seen == ["drive-s1"], "SharePoint must resolve sites/{id}/drive, not me/drive"


def test_graph_onedrive_routes_via_me_drive(monkeypatch):
    from core.providers.storage._graph_base import _DRIVE_ID_CACHE
    from core.providers.storage.onedrive import OneDriveFileStore
    _DRIVE_ID_CACHE.clear()
    client = _FakeGraphClient(_FakeDrive())
    seen = _resolved_drive_ids(client, monkeypatch)
    OneDriveFileStore(client=client)._drive()
    assert seen == ["drive-me"]


def test_graph_drive_id_is_resolved_once_per_client(monkeypatch):
    """Resolving the drive is a network round trip. Doing it per path operation
    would double the request count of every read and write."""
    from core.providers.storage._graph_base import _DRIVE_ID_CACHE
    from core.providers.storage.onedrive import OneDriveFileStore
    _DRIVE_ID_CACHE.clear()
    client = _FakeGraphClient(_FakeDrive())
    seen = _resolved_drive_ids(client, monkeypatch)
    store = OneDriveFileStore(client=client)
    store._drive(); store._drive(); store._drive()
    assert len(seen) == 3, "by_drive_id is cheap; the .get() behind it is not"
    calls = []
    orig = client.me.drive.get

    async def counting_get():
        calls.append(1)
        return await orig()

    client.me.drive.get = counting_get
    store._drive(); store._drive()
    assert calls == [], "the drive id must be cached, not re-fetched per call"


def test_graph_missing_drive_names_the_delegated_token_requirement():
    """/me/drive needs a DELEGATED token. An app-only credential has no /me at
    all, and the resulting empty response must say so — this is the single most
    likely way a first live run fails."""
    from core.providers.storage._graph_base import _DRIVE_ID_CACHE, _drive_root
    _DRIVE_ID_CACHE.clear()

    class _NoDrive:
        async def get(self):
            return None

    client = SimpleNamespace(me=SimpleNamespace(drive=_NoDrive()))
    with pytest.raises(RuntimeError, match="DELEGATED"):
        _drive_root(client, site_id=None)


def test_graph_unavailable_client_raises_clear_message():
    from core.providers.storage._graph_base import _UnavailableGraphClient
    c = _UnavailableGraphClient()
    with pytest.raises(RuntimeError, match="pip install msgraph-sdk"):
        c.me.drive.root


# ── Microsoft Graph mail provider (async fake client) ────────────────────────

def _fake_message(msg_id="m1", subject="Hi", to=("b@x.com",),
                  from_addr="a@x.com", has_attachments=False):
    return SimpleNamespace(
        id=msg_id,
        subject=subject,
        to_recipients=[SimpleNamespace(email_address=SimpleNamespace(address=a))
                       for a in to],
        from_=SimpleNamespace(email_address=SimpleNamespace(address=from_addr)),
        received_date_time="2026-01-01T00:00:00Z",
        has_attachments=has_attachments,
        additional_data={},
    )


class _FakeMessagesBuilder:
    def __init__(self, page):
        self._page = page
        self.MessagesRequestBuilderGetQueryParameters = SimpleNamespace
        self.MessagesRequestBuilderGetRequestConfiguration = SimpleNamespace

    async def get(self, request_configuration=None):
        return self._page

    def with_url(self, url):
        return self

    def by_message_id(self, message_id):
        return _FakeMessageItemBuilder(self._page)


class _FakeMessageItemBuilder:
    def __init__(self, page):
        self._page = page
        self.attachments = _FakeAttachmentsBuilder()


class _FakeAttachmentsBuilder:
    async def get(self):
        return SimpleNamespace(value=[
            SimpleNamespace(name="inv.pdf", content_bytes=b"PDF",
                            content_type="application/pdf"),
        ])


class _FakeSendMailBuilder:
    def __init__(self):
        self.last_body = None

    async def post(self, request_body):
        self.last_body = request_body
        return None


class _FakeMailClient:
    def __init__(self, page):
        self._page = page
        self.me = SimpleNamespace(
            messages=_FakeMessagesBuilder(page),
            send_mail=_FakeSendMailBuilder(),
        )


def test_microsoft_fetch_messages_maps_page():
    from core.providers.mail.microsoft_provider import MicrosoftProvider
    page = SimpleNamespace(
        value=[_fake_message(), _fake_message("m2", "Second", ("c@x.com",))],
        odata_next_link="https://graph/next",
    )
    p = MicrosoftProvider(client=_FakeMailClient(page))
    res = p.fetch_messages(query="from:a@x.com", max_results=10)
    assert len(res.messages) == 2
    assert res.messages[0].subject == "Hi"
    assert res.messages[0].to == ["b@x.com"]
    assert res.messages[0].from_ == "a@x.com"
    assert res.next_page_token == "https://graph/next"


def test_microsoft_fetch_attachments():
    from core.providers.mail.microsoft_provider import MicrosoftProvider
    page = SimpleNamespace(value=[_fake_message()], odata_next_link=None)
    p = MicrosoftProvider(client=_FakeMailClient(page))
    atts = p.fetch_attachments("m1")
    assert len(atts) == 1
    assert atts[0].filename == "inv.pdf"
    assert atts[0].content == b"PDF"


def test_microsoft_send_message_builds_request_body(monkeypatch):
    """send_message must build a SendMailPostRequestBody with a Message model —
    not call Message.to_dict() (which is not a model method) and not assign a
    collection response to msg.attachments."""
    import sys
    from types import ModuleType

    # Fake the msgraph model modules imported inside send_message.
    fake_models = {
        "msgraph": ModuleType("msgraph"),
        "msgraph.generated": ModuleType("msgraph.generated"),
        "msgraph.generated.models": ModuleType("msgraph.generated.models"),
        "msgraph.generated.models.message": ModuleType("msgraph.generated.models.message"),
        "msgraph.generated.models.recipient": ModuleType("msgraph.generated.models.recipient"),
        "msgraph.generated.models.email_address": ModuleType("msgraph.generated.models.email_address"),
        "msgraph.generated.models.item_body": ModuleType("msgraph.generated.models.item_body"),
        "msgraph.generated.models.body_type": ModuleType("msgraph.generated.models.body_type"),
        "msgraph.generated.models.file_attachment": ModuleType("msgraph.generated.models.file_attachment"),
        "msgraph.generated.users": ModuleType("msgraph.generated.users"),
        "msgraph.generated.users.item": ModuleType("msgraph.generated.users.item"),
        "msgraph.generated.users.item.send_mail": ModuleType("msgraph.generated.users.item.send_mail"),
        "msgraph.generated.users.item.send_mail.send_mail_post_request_body":
            ModuleType("msgraph.generated.users.item.send_mail.send_mail_post_request_body"),
    }
    class _Message:
        def __init__(self):
            self.subject = None
            self.body = None
            self.to_recipients = None
            self.attachments = None
    class _Recipient:
        def __init__(self, email_address=None):
            self.email_address = email_address
    class _EmailAddress:
        def __init__(self, address=None):
            self.address = address
    class _ItemBody:
        def __init__(self, content=None, content_type=None):
            self.content = content
            self.content_type = content_type
    class _BodyType:
        # Mirrors msgraph.generated.models.body_type.BodyType, whose members are
        # Pascal-case. This fake said TEXT, matching the production code's
        # BodyType.TEXT — which does not exist, so every real create_draft and
        # send_message died with AttributeError while this test stayed green.
        # Found live 2026-08-11. Do not "simplify" these names.
        Text = "text"
        Html = "html"
    class _FileAttachment:
        def __init__(self):
            self.name = None
            self.content_type = None
            self.content_bytes = None
    class _SendMailPostRequestBody:
        # Mirrors the real SDK surface: `save_to_sent_items` exists there and
        # the provider sets it. A fake missing the field would still "work"
        # (Python creates it on assignment) and would prove nothing — the
        # failure mode CLAUDE.md records for the Graph fakes.
        def __init__(self):
            self.message = None
            self.save_to_sent_items = None

    fake_models["msgraph.generated.models.message"].Message = _Message
    fake_models["msgraph.generated.models.recipient"].Recipient = _Recipient
    fake_models["msgraph.generated.models.email_address"].EmailAddress = _EmailAddress
    fake_models["msgraph.generated.models.item_body"].ItemBody = _ItemBody
    fake_models["msgraph.generated.models.body_type"].BodyType = _BodyType
    fake_models["msgraph.generated.models.file_attachment"].FileAttachment = _FileAttachment
    fake_models["msgraph.generated.users.item.send_mail.send_mail_post_request_body"].SendMailPostRequestBody = _SendMailPostRequestBody

    for name, mod in fake_models.items():
        monkeypatch.setitem(sys.modules, name, mod)

    # send_message applies internal_subject() (backlog W3 hard rule). This test
    # is about request-body construction, so pin the prefix to identity.
    monkeypatch.setattr(
        "core.email_subject.internal_subject",
        lambda subject: subject,
    )

    from core.providers.mail.microsoft_provider import MicrosoftProvider
    from core.providers.mail.base import MailAttachment

    client = _FakeMailClient(SimpleNamespace(value=[], odata_next_link=None))
    p = MicrosoftProvider(client=client)
    p.send_message(
        to=["b@x.com"],
        subject="Test",
        body="Hello",
        attachments=[MailAttachment(filename="f.pdf", content=b"PDF",
                                    content_type="application/pdf")],
    )
    body = client.me.send_mail.last_body
    assert isinstance(body, _SendMailPostRequestBody)
    assert body.message.subject == "Test"
    assert body.message.body.content == "Hello"
    assert body.message.to_recipients[0].email_address.address == "b@x.com"
    # attachments is a list of FileAttachment models, not a collection response
    assert isinstance(body.message.attachments, list)
    assert body.message.attachments[0].name == "f.pdf"
    assert body.message.attachments[0].content_bytes == b"PDF"
    # Sent mail is retained. Graph's default for an app-only send DISCARDS the
    # copy, which made "what did this platform send?" answerable on Gmail (it
    # always retains) and unanswerable on Outlook — a divergence in the audit
    # trail, and the reason folder_scope='sent' could only be asserted to
    # return a list rather than to find anything.
    assert body.save_to_sent_items is True, (
        "save_to_sent_items must be set explicitly; Graph's default drops the "
        "sent copy for an app-only send")


def test_graph_onedrive_can_target_a_named_user(monkeypatch):
    """`/me/drive` needs a delegated token; client-credentials has no /me at
    all. An app-only deployment must be able to name the drive owner —
    `/users/{upn}/drive` — or OneDrive is simply unreachable for it."""
    from core.providers.storage._graph_base import _DRIVE_ID_CACHE
    from core.providers.storage.onedrive import OneDriveFileStore
    _DRIVE_ID_CACHE.clear()
    client = _FakeGraphClient(_FakeDrive())
    seen = _resolved_drive_ids(client, monkeypatch)
    OneDriveFileStore(client=client, user_id="a@b.com")._drive()
    assert seen == ["drive-user-a@b.com"], "must resolve /users/{id}/drive, not /me/drive"


def test_graph_me_path_is_still_used_when_no_user_named(monkeypatch):
    from core.providers.storage._graph_base import _DRIVE_ID_CACHE
    from core.providers.storage.onedrive import OneDriveFileStore
    _DRIVE_ID_CACHE.clear()
    client = _FakeGraphClient(_FakeDrive())
    seen = _resolved_drive_ids(client, monkeypatch)
    OneDriveFileStore(client=client)._drive()
    assert seen == ["drive-me"]


def test_graph_me_failure_names_the_delegated_requirement_only_for_me():
    """The hint belongs on the /me path. Telling someone who explicitly named a
    site 'you need a delegated token' would send them the wrong way."""
    from core.providers.storage._graph_base import _DRIVE_ID_CACHE, _drive_root
    _DRIVE_ID_CACHE.clear()

    class _NoDrive:
        async def get(self):
            return None

    me_client = SimpleNamespace(me=SimpleNamespace(drive=_NoDrive()))
    with pytest.raises(RuntimeError, match="DELEGATED"):
        _drive_root(me_client, site_id=None)

    _DRIVE_ID_CACHE.clear()
    site_client = SimpleNamespace(
        sites=SimpleNamespace(by_site_id=lambda s: SimpleNamespace(drive=_NoDrive())))
    with pytest.raises(RuntimeError) as exc:
        _drive_root(site_client, site_id="s1")
    assert "DELEGATED" not in str(exc.value)
    assert "site s1" in str(exc.value)


# ── The async bridge must survive more than one call ─────────────────────────

def test_graph_bridge_reuses_a_single_event_loop():
    """`asyncio.run()` per call creates and closes a fresh loop each time.
    GraphServiceClient holds an httpx AsyncClient whose connection pool binds
    to whichever loop first used it, so the SECOND Graph call died with
    `RuntimeError: Event loop is closed`.

    Every real operation makes more than one call — makedirs walks each path
    segment, write_bytes resolves the parent then uploads — so the providers
    were effectively single-shot against a real tenant. No mocked test could
    see it: the fakes never open a socket. Found on the first live run that got
    far enough to make two requests (2026-08-11).
    """
    import asyncio as _a
    from core.providers.storage._graph_base import _run

    async def get_loop():
        return _a.get_running_loop()

    # Compare the loop OBJECTS, holding references. Comparing id() would pass
    # against the broken version too: the closed loop is collected and the next
    # one is frequently allocated at the same address.
    first, second, third = _run(get_loop()), _run(get_loop()), _run(get_loop())
    assert first is second is third, "each Graph call must not build its own loop"
    assert not first.is_closed(), (
        "the bridge loop must stay open between calls — httpx's connection "
        "pool is bound to it, and closing it is what produced "
        "'RuntimeError: Event loop is closed' on the second Graph call"
    )


def test_graph_bridge_keeps_the_loop_usable_after_a_failed_call():
    """The live failure interleaved: a request 401s, then the NEXT call dies on
    the dead loop while releasing that connection. An exception must not take
    the shared loop down with it."""
    import asyncio as _a
    from core.providers.storage._graph_base import _run

    async def boom():
        raise ValueError("simulated Graph 401")

    async def get_loop():
        return _a.get_running_loop()

    with pytest.raises(ValueError):
        _run(boom())
    loop = _run(get_loop())
    assert not loop.is_closed(), "a failed call must not close the shared loop"


def test_graph_bridge_still_refuses_a_call_from_inside_its_own_loop():
    """The one nesting that must be refused: re-entering the bridge from the
    bridge's own loop submits to that loop and then blocks it waiting for
    itself — a permanent deadlock, and a genuine misuse (a provider calling
    itself from inside an awaited Graph callback).

    The check used to be "is ANY loop running in this thread", which refused
    this case only as a side effect of refusing every caller that happened to
    share a thread with an unrelated loop. See the test below for why that was
    itself a bug.
    """
    from core.providers.storage._graph_base import _run

    async def inner():
        return 1

    async def outer():
        # Runs ON the bridge loop, so this re-entry is the deadlock case.
        with pytest.raises(RuntimeError, match="own event loop"):
            _run(inner())
        return "refused"

    assert _run(outer()) == "refused"


def test_graph_bridge_works_while_an_unrelated_loop_runs_in_this_thread():
    """A Graph call must not care what else the CALLING thread is doing.

    pytest-playwright keeps its driver's asyncio loop alive for the whole
    session. Because the bridge used `run_until_complete` on the caller's
    thread, every Graph call after `tests/test_dashboard_ui.py` ran died with
    "cannot run inside an already-running asyncio event loop" — 19 failures in
    this file in a whole-suite run, none when it ran alone. The two loops have
    nothing to do with each other; the bridge owns its own thread now, so the
    caller's loop is irrelevant.

    This reproduces the collision directly rather than depending on test
    ordering: drive `_run` from inside a foreign running loop.

    Note the two branches. Once pytest-playwright has run, a loop is ALREADY
    running in this thread — so much so that `asyncio.run()` itself refuses
    ("cannot be called from a running event loop") and the test cannot even
    build its own scenario. That state IS the scenario, so take it as given.
    Otherwise construct a foreign loop explicitly.
    """
    import asyncio as _a
    from core.providers.storage._graph_base import _run

    async def graph_call():
        return "graph-result"

    try:
        _a.get_running_loop()
    except RuntimeError:
        pass                      # no foreign loop here — build one below
    else:
        # A foreign loop already occupies this thread. Calling straight into
        # the bridge is precisely what used to raise.
        assert _run(graph_call()) == "graph-result"
        return

    async def foreign_loop_caller():
        assert _a.get_running_loop() is not None
        return _run(graph_call())

    foreign = _a.new_event_loop()
    try:
        assert foreign.run_until_complete(foreign_loop_caller()) == "graph-result"
    finally:
        foreign.close()


def test_graph_bridge_loop_runs_off_the_calling_thread():
    """The property the fix rests on: Graph coroutines execute on the bridge's
    own thread, never the caller's."""
    import threading as _t
    from core.providers.storage._graph_base import _run

    async def whoami():
        return _t.current_thread().name

    assert _run(whoami()) == "graph-bridge-loop"
    assert _t.current_thread().name != "graph-bridge-loop"


# ── Graph mail: /me is unusable app-only, exactly as it was for storage ──────

def test_graph_mail_can_target_a_named_mailbox():
    """Every call in MicrosoftProvider used `client.me`, and `/me` does not
    exist for an app-only token — Graph answers `400 /me request is only valid
    with delegated authentication flow` whatever permissions the app holds.
    This system authenticates Graph with client credentials, so the entire
    Outlook path was unusable. Verified live 2026-08-11: `/me` → 400, a named
    mailbox → 403 (reachable, pending a Mail grant)."""
    from core.providers.mail.microsoft_provider import MicrosoftProvider

    seen = []
    users = SimpleNamespace(by_user_id=lambda uid: (seen.append(uid), SimpleNamespace())[1])
    client = SimpleNamespace(me=SimpleNamespace(), users=users)

    p = MicrosoftProvider(client=client, user_id="ap.test@example.com")
    p._mailbox(client)
    assert seen == ["ap.test@example.com"]


def test_graph_mail_falls_back_to_me_when_no_mailbox_named():
    """Delegated deployments still work unchanged."""
    from core.providers.mail.microsoft_provider import MicrosoftProvider
    me = SimpleNamespace()
    client = SimpleNamespace(me=me, users=SimpleNamespace(by_user_id=lambda u: "WRONG"))
    assert MicrosoftProvider(client=client)._mailbox(client) is me


def test_graph_mail_accepts_the_mailbox_alias():
    from core.providers.mail.microsoft_provider import MicrosoftProvider
    seen = []
    client = SimpleNamespace(
        me=SimpleNamespace(),
        users=SimpleNamespace(by_user_id=lambda u: (seen.append(u), SimpleNamespace())[1]))
    MicrosoftProvider(client=client, mailbox="om@example.com")._mailbox(client)
    assert seen == ["om@example.com"]


def test_no_graph_provider_hardcodes_the_me_endpoint():
    """The sweep that should have happened the first time.

    `/me/drive` was fixed in the storage layer on 2026-08-11 and the identical
    `/me/messages` bug survived in the mail provider for hours, because the fix
    was applied to the one call site a test reached rather than to the pattern.
    Any Graph provider must route through a helper that can name the principal.
    """
    import re
    root = Path(__file__).resolve().parents[2]
    # /me is legitimate INSIDE the addressing helper — that is the fallback for
    # a delegated credential. It is illegitimate anywhere else.
    HELPERS = ("_mailbox", "_drive_root")
    offenders = []
    for rel in ("core/providers/mail/microsoft_provider.py",
                "core/providers/storage/_graph_base.py",
                "core/providers/storage/onedrive.py",
                "core/providers/storage/sharepoint.py"):
        src = (root / rel).read_text()
        code = re.sub(r'("""|\'\'\')(?:.|\n)*?\1', "", src)   # drop docstrings
        code = re.sub(r"#.*", "", code)                        # drop comments
        chunks = re.split(r"\n(?=\s*def )", code)
        outside = [c for c in chunks
                   if not any(re.match(rf"\s*def {h}\b", c) for h in HELPERS)]
        if any(re.search(r"\bclient\.me\b", c) for c in outside):
            offenders.append(rel)
    assert not offenders, (
        f"{offenders} address /me directly. Use the provider's mailbox/drive "
        "helper so an app-only credential can name the principal."
    )


def test_body_type_fake_matches_the_real_sdk_enum():
    """The fake for BodyType said TEXT, matching the production code's
    `BodyType.TEXT` — a member that does not exist. Every real draft and send
    died with AttributeError while this suite stayed green, until the provider
    was finally run against a live mailbox (2026-08-11).

    When msgraph is installed, hold the fake to the real thing."""
    pytest.importorskip("msgraph", reason="only checkable with the SDK present")
    from msgraph.generated.models.body_type import BodyType
    real = {m for m in dir(BodyType) if m[:1].isupper() and not m.startswith("_")}
    assert {"Text", "Html"} <= real, real

    src = (Path(__file__).resolve().parents[2]
           / "core/providers/mail/microsoft_provider.py").read_text()
    import re
    for used in set(re.findall(r"BodyType\.(\w+)", src)):
        assert used in real, f"BodyType.{used} does not exist; members are {sorted(real)}"


# ── Graph $search must be quoted ─────────────────────────────────────────────

@pytest.mark.parametrize("query,expected", [
    ("", None), ("   ", None),
    ("subject:foo", '"subject:foo"'),
    ("plain text", '"plain text"'),
    ('"already quoted"', '"already quoted"'),
])
def test_graph_search_quoting(query, expected):
    """Graph wants the whole KQL expression quoted — $search="subject:foo".
    Passing it raw returned `400 Syntax error: character ':' is not valid at
    position 7`, so even the operators the MailProvider protocol documents as
    portable were broken. Verified live 2026-08-11."""
    from core.providers.mail.microsoft_provider import _graph_search
    assert _graph_search(query) == expected


def test_fetch_messages_passes_the_quoted_search_to_graph():
    """The quoting has to reach the request, not just exist as a helper."""
    from core.providers.mail.microsoft_provider import MicrosoftProvider

    captured = {}

    class _Msgs:
        @staticmethod
        def MessagesRequestBuilderGetQueryParameters(**kw):
            captured.update(kw)
            return SimpleNamespace(**kw)

        @staticmethod
        def MessagesRequestBuilderGetRequestConfiguration(**kw):
            return SimpleNamespace(**kw)

        @staticmethod
        async def get(request_configuration=None):
            return SimpleNamespace(value=[], odata_next_link=None)

    client = SimpleNamespace(
        me=SimpleNamespace(messages=_Msgs()),
        users=SimpleNamespace(by_user_id=lambda u: SimpleNamespace(messages=_Msgs())))

    MicrosoftProvider(client=client, user_id="a@b.com").fetch_messages(
        query="subject:Invoice", max_results=7)
    assert captured["search"] == '"subject:Invoice"', captured
    assert captured["top"] == 7
