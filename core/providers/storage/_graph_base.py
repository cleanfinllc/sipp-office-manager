"""Shared Microsoft Graph plumbing for OneDrive + SharePoint FileStore backends.

Both OneDrive (``me/drive``) and SharePoint (``sites/{site_id}/drive``) talk to
the same Graph drive API; only the root context differs. This module centralizes
the GraphServiceClient build (azure-identity TokenCredential), the drive root
resolution, and the common path→drive-item operations so the two backends stay
thin.

Per the platform research: ``msgraph-sdk-python`` + ``azure-identity`` is the
canonical, maintained stack for OneDrive/SharePoint in 2025-2026 (``adlfs`` is
Azure Blob/ADLS only and does NOT cover OneDrive/SharePoint).

The msgraph SDK is fully async — every ``get()`` / ``post()`` / ``put()`` /
``patch()`` / ``delete()`` returns a coroutine and query parameters are passed
via ``RequestConfiguration``, never as invented kwargs. The FileStore /
MailProvider protocols are synchronous, so this module exposes an async core
plus ``_run(coro)`` — a bridge that executes a coroutine via ``asyncio.run``
and raises clearly if called from inside a running event loop.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Optional


class _BodyModel:
    """Duck-typed stand-in for a Kiota request body when the SDK is absent.

    Reachable only with an injected client (the unit fakes): with msgraph
    missing and no client passed, ``build_graph_client`` returns
    ``_UnavailableGraphClient`` — which raises a clear error — so a stand-in is
    never handed to Kiota. It carries the attribute surface the translation
    layer sets (``name``, ``folder``, ``parent_reference.id``,
    ``additional_data``) and is deliberately NOT a dict, so the fakes' "bodies
    are models, not dicts" assertion still holds.
    """


def _graph_models() -> tuple[Any, Any, Any]:
    """``(DriveItem, Folder, ItemReference)`` — the real Kiota models when the
    SDK is installed, duck-typed stand-ins otherwise.

    ``requirements-graph.txt`` requires the package to import and its storage
    tests to run WITHOUT the SDK (they inject fakes). Importing the models
    eagerly here was the one place that broke that promise, so the five Graph
    round-trip tests needed the optional extra to pass.
    """
    try:
        from msgraph.generated.models.drive_item import DriveItem
        from msgraph.generated.models.folder import Folder
        from msgraph.generated.models.item_reference import ItemReference
    except ImportError:
        return _BodyModel, _BodyModel, _BodyModel
    return DriveItem, Folder, ItemReference


def _folder_body(name: str) -> Any:
    """A create-folder body as a typed model.

    Kiota serializes by calling `serialize()` on the body, so a plain dict
    raises `AttributeError: 'dict' object has no attribute 'serialize'`. The
    raw-JSON shape this layer used is what a `requests`-based Graph client
    takes; msgraph-sdk 1.x does not. `@microsoft.graph.conflictBehavior` has no
    model field and rides in `additional_data`.
    """
    DriveItem, Folder, _ItemReference = _graph_models()
    item = DriveItem()
    item.name = name
    item.folder = Folder()
    item.additional_data = {"@microsoft.graph.conflictBehavior": "replace"}
    return item


def _move_body(dest_item_id: str, new_name: str | None = None) -> Any:
    """A move (re-parent) body as a typed model."""
    DriveItem, _Folder, ItemReference = _graph_models()
    item = DriveItem()
    ref = ItemReference()
    ref.id = dest_item_id
    item.parent_reference = ref
    if new_name:
        item.name = new_name
    return item


class _FakeGraphItem:
    """Minimal stand-in for a Graph drive item when the SDK is unavailable."""

    def __init__(self, path: str, name: str | None = None, is_dir: bool = False,
                 size: int | None = None):
        self.path = path
        self.name = name or path.rstrip("/").rsplit("/", 1)[-1]
        self.is_dir = is_dir
        self.size = size


def build_graph_client(token_credential: Any = None, client: Any = None,
                       scopes: Optional[list[str]] = None):
    """Return a GraphServiceClient, building one lazily if not supplied.

    If the msgraph SDK is not installed and no client was passed, returns a
    sentinel guard that raises on use — so importing the storage backends never
    crashes, but actually using them without the SDK gives a clear error.
    """
    if client is not None:
        return client
    try:
        from msgraph import GraphServiceClient  # noqa: F401
    except Exception:
        return _UnavailableGraphClient()
    from azure.identity import DefaultAzureCredential
    cred = token_credential or DefaultAzureCredential()
    from msgraph import GraphServiceClient
    return GraphServiceClient(cred, scopes or ["https://graph.microsoft.com/.default"])


class _UnavailableGraphClient:
    def __getattr__(self, _name: str) -> Any:
        raise RuntimeError(
            "Microsoft Graph SDK is not installed. pip install msgraph-sdk azure-identity "
            "to use the OneDrive/SharePoint storage backends.")


_LOOP: Any = None
_LOOP_THREAD: Any = None
_LOOP_LOCK = threading.Lock()


def _bridge_loop() -> Any:
    """The one event loop every Graph call runs on, for the process's lifetime.

    It lives in its own daemon thread. Two separate reasons, both learned from
    real failures:

    **One loop, never closed.** This used to be ``asyncio.run(coro)``, which
    creates a fresh loop per call and closes it on return. That cannot work
    with a persistent client: ``GraphServiceClient`` holds an httpx
    ``AsyncClient`` whose connection pool binds to whichever loop first used
    it, so the *second* Graph call tries to release a connection against the
    first call's dead loop and dies with

        RuntimeError: Event loop is closed

    Every real operation makes more than one call — ``makedirs`` walks each
    path segment, ``write_bytes`` resolves the parent then uploads — so the
    providers were effectively single-shot. Found on the first live run that
    got far enough to make two requests (2026-08-11); no mocked test could see
    it, because the fakes never open a socket.

    **Its own thread.** ``run_until_complete`` on the calling thread cannot
    start while that thread already has a running loop, so a Graph call made
    from a thread someone else's loop happens to occupy failed — even though
    the two loops have nothing to do with each other. pytest-playwright keeps
    its driver's loop alive for the whole session, which made **every** Graph
    call in the suite fail after `tests/test_dashboard_ui.py` ran: 19 failures
    in `test_provider_abstractions.py`, none when that file ran alone. Owning
    the thread makes the bridge independent of whatever the caller's thread is
    doing, which is what a synchronous API should be.
    """
    global _LOOP, _LOOP_THREAD
    with _LOOP_LOCK:
        if _LOOP is None or _LOOP.is_closed():
            _LOOP = asyncio.new_event_loop()
            _LOOP_THREAD = threading.Thread(
                target=_serve_bridge_loop, args=(_LOOP,),
                name="graph-bridge-loop", daemon=True)
            _LOOP_THREAD.start()
        return _LOOP


def _serve_bridge_loop(loop: Any) -> None:
    """Run the bridge loop forever on its own thread."""
    asyncio.set_event_loop(loop)
    loop.run_forever()


def _run(coro: Any) -> Any:
    """Execute an async Graph coroutine and return its result.

    Bridge between the async msgraph SDK and the synchronous FileStore /
    MailProvider protocols. The coroutine is submitted to the bridge's own
    loop and this thread blocks on the result, so a caller may be anywhere:
    plain sync code, a worker thread, or a thread that already has an
    unrelated event loop running (a Playwright driver, a notebook kernel, an
    ASGI server).

    The ONE case that must still be refused is a call made from inside the
    bridge's own loop — submitting to a loop and then blocking that same loop
    waiting for it deadlocks permanently. That is a genuine misuse (a provider
    calling itself from within an awaited Graph callback); the old check
    refused it, but only as a side effect of refusing every running loop, and
    that over-broad rule was itself a bug.
    """
    loop = _bridge_loop()
    if threading.current_thread() is _LOOP_THREAD:
        coro.close()             # don't leave an un-awaited coroutine warning
        raise RuntimeError(
            "This sync FileStore/MailProvider call was made from inside the "
            "Graph bridge's own event loop, which would deadlock: it submits "
            "to that loop and blocks waiting for it. Await the msgraph "
            "coroutine directly instead of going back through _run().")
    return asyncio.run_coroutine_threadsafe(coro, loop).result()


GRAPH_V1 = "https://graph.microsoft.com/v1.0"


class _Children:
    """`item.children`, re-addressed from the drive on every use."""

    def __init__(self, drive: Any, item_id: str, drive_id: str = ""):
        self._drive, self._item_id, self._drive_id = drive, item_id, drive_id

    def _b(self):
        return self._drive.items.by_drive_item_id(self._item_id).children

    def get(self, *a, **kw):
        return self._b().get(*a, **kw)

    def post(self, *a, **kw):
        return self._b().post(*a, **kw)

    def by_drive_item_id(self, item_id: str) -> "_DriveItem":
        return _DriveItem(self._drive, item_id, self._drive_id)


class _Items:
    def __init__(self, drive: Any, drive_id: str = ""):
        self._drive, self._drive_id = drive, drive_id

    def by_drive_item_id(self, item_id: str) -> "_DriveItem":
        return _DriveItem(self._drive, item_id, self._drive_id)


class _DriveItem:
    """A drive item addressed as `/drives/{drive}/items/{id}` — always.

    msgraph-sdk 1.x cannot chain item builders the way this layer assumed.
    Against the real SDK:

      * `children.by_drive_item_id(...)` does not exist. Kiota names it
        `by_drive_item_id1`, because the enclosing path already binds a
        `drive_item_id`.
      * That accessor returns a **reduced** builder carrying only `get` and
        `content` — no `children`, no `patch`, no `delete`. So a chained walk
        cannot descend past one level, rename, move or delete.
      * `drives.by_drive_id(x).root` is a `RootRequestBuilder` with only `get`
        and `content` — no `children`, no `items`.

    Only `drives.by_drive_id(d).items.by_drive_item_id(i)` is the full
    `DriveItemItemRequestBuilder`. So every hop re-addresses from the drive
    instead of chaining, and this wrapper keeps that detail out of the callers,
    which still say `current.children.by_drive_item_id(id).content`.

    `"root"` is a valid item id in Graph (`/drives/{d}/items/root`), so the
    root needs no special case.
    """

    def __init__(self, drive: Any, item_id: str, drive_id: str = ""):
        self._drive = drive
        self.item_id = item_id
        self._drive_id = drive_id

    def _b(self):
        return self._drive.items.by_drive_item_id(self.item_id)

    @property
    def children(self) -> _Children:
        return _Children(self._drive, self.item_id, self._drive_id)

    @property
    def items(self) -> _Items:
        return _Items(self._drive, self._drive_id)

    def new_child_content(self, name: str):
        """Content builder for a NEW child file of this item.

        Graph creates a file by PUTting its bytes, not by POSTing a DriveItem
        with a `file` facet — that is only how folders are made. The target is
        the colon-path form `/items/{parent}:/{name}:/content`, which Kiota
        does not generate an accessor for, so it is addressed through the
        documented `with_url` escape hatch.
        """
        from urllib.parse import quote
        if not self._drive_id:
            raise RuntimeError("drive id unknown — cannot address a new child by name")
        url = (f"{GRAPH_V1}/drives/{self._drive_id}"
               f"/items/{self.item_id}:/{quote(name)}:/content")
        return self._b().content.with_url(url)

    @property
    def content(self):
        return self._b().content

    def get(self, *a, **kw):
        return self._b().get(*a, **kw)

    def patch(self, *a, **kw):
        return self._b().patch(*a, **kw)

    def delete(self, *a, **kw):
        return self._b().delete(*a, **kw)


_DRIVE_ID_CACHE: dict[Any, str] = {}


def _drive_root(client, site_id: str | None, user_id: str | None = None) -> Any:
    """Return the drive root request builder for OneDrive or SharePoint.

    Three addressing modes, and the choice is forced by the credential:

    | mode        | endpoint                | works with            |
    |-------------|-------------------------|-----------------------|
    | `user_id`   | `/users/{id}/drive`     | app-only or delegated |
    | `site_id`   | `/sites/{id}/drive`     | app-only or delegated |
    | neither     | `/me/drive`             | **delegated only**    |

    `/me` does not exist for an app-only token — Graph answers
    `400 /me request is only valid with delegated authentication flow`,
    whatever permissions the app has been granted. A client-credentials
    deployment (client id + secret, no signed-in user) must therefore name the
    drive it means, via `user_id` or `site_id`.

    This used to be ``client.me.drive.root`` / ``client.sites…drive.root``,
    which cannot work against the real SDK and never did. In
    msgraph-sdk-python 1.x, ``me.drive`` and ``sites.by_site_id(…).drive`` are
    ``DriveRequestBuilder``s, whose entire public surface is ``get()`` — they
    fetch the Drive *resource*. ``root`` lives on
    ``drives.by_drive_id(<id>)``, a ``DriveItemRequestBuilder``. So the real
    sequence is two calls: resolve the drive, then address its root.

    Every mocked test passed against the old code because the fakes were built
    to the shape the code assumed. The first line of the first live test —
    before any credential was even needed — raised
    ``AttributeError: 'DriveRequestBuilder' object has no attribute 'root'``
    (2026-08-11). That is the entire argument for OPEN_WORK item 10.

    The drive id is cached per client: it does not change for the lifetime of a
    credential, and re-resolving it would add a network round trip to every
    single path operation.
    """
    key = (id(client), site_id, user_id)
    drive_id = _DRIVE_ID_CACHE.get(key)
    if drive_id is None:
        if site_id:
            builder, who = client.sites.by_site_id(site_id).drive, f"site {site_id}"
        elif user_id:
            builder, who = client.users.by_user_id(user_id).drive, f"user {user_id}"
        else:
            builder, who = client.me.drive, "the signed-in user (/me/drive)"
        drive = _run(builder.get())
        drive_id = getattr(drive, "id", None)
        if not drive_id:
            hint = ""
            if not site_id and not user_id:
                hint = (" /me/drive requires a DELEGATED (user) token — an "
                        "app-only credential has no /me at all. Pass user_id "
                        "or site_id to name the drive explicitly.")
            raise RuntimeError(
                f"Microsoft Graph returned no drive for {who}.{hint}")
        _DRIVE_ID_CACHE[key] = drive_id
    return _DriveItem(client.drives.by_drive_id(drive_id), "root", drive_id)


def _last_item_id(root: Any, parts: list[str]) -> tuple[str | None, Any]:
    """Walk a path and return (leaf_item_id, leaf_builder).

    ``parts`` is the split path (e.g. ['folder', 'file.pdf']). The leaf id is
    captured from the *drive item* (e.g. ``children.value[i].id``) — never from
    the request builder, which has no id. Returns (None, None) if any segment
    is missing.
    """
    current = root
    last_id: str | None = None
    for seg in parts:
        try:
            children = current.children.get()
            children = _run(children) if asyncio.iscoroutine(children) else children
            item = next((c for c in (children.value or []) if c.name == seg), None)
        except Exception:
            return None, None
        if item is None:
            return None, None
        last_id = item.id
        current = current.children.by_drive_item_id(item.id)
    return last_id, current


def _item_id_for_path(drive_root: Any, path: str) -> str | None:
    """Resolve a provider-relative path to a drive item id, or None if missing.

    Always resolves against the passed ``drive_root`` (OneDrive or SharePoint)
    — the client itself is not needed because the SDK request builders already
    carry their client context. Returns the real drive-item id (the bug here
    previously returned a request-builder id, so ``exists()`` was permanently
    ``False``).
    """
    parts = [p for p in path.split("/") if p]
    if not parts:
        return None
    leaf_id, _ = _last_item_id(drive_root, parts)
    return leaf_id


def _download_content(drive_root: Any, path: str) -> bytes:
    """Download file bytes for a path via Graph content stream."""
    parts = [p for p in path.split("/") if p]
    if not parts:
        raise FileNotFoundError(f"path not found: {path}")
    leaf_id, leaf_builder = _last_item_id(drive_root, parts)
    if leaf_id is None:
        raise FileNotFoundError(f"path not found: {path}")
    # leaf_builder is the nested children.by_drive_item_id(...) chain for the
    # leaf item — its .content is the content request builder for that item.
    resp = _run(leaf_builder.content.get())
    return resp.read() if hasattr(resp, "read") else resp


def _upload_content(drive_root: Any, path: str, data: bytes) -> None:
    """Upload bytes to a path. Creates missing folders and replaces existing items."""
    parts = [p for p in path.split("/") if p]
    if not parts:
        raise ValueError("empty upload path")
    *dirs, filename = parts
    parent = drive_root
    for d in dirs:
        children = _run(parent.children.get())
        item = next((c for c in (children.value or []) if c.name == d), None)
        if item is None:
            created = _run(parent.children.post(body=_folder_body(d)))
            parent = parent.children.by_drive_item_id(created.id)
        else:
            parent = parent.children.by_drive_item_id(item.id)
    # Upload/replace the file. POST /children with a `file` facet does NOT
    # create a file in Graph — content is written with PUT. An existing item is
    # addressed by id; a new one by name under its parent.
    children = _run(parent.children.get())
    existing = next((c for c in (children.value or []) if c.name == filename), None)
    if existing is not None:
        _run(parent.children.by_drive_item_id(existing.id).content.put(data))
    else:
        _run(parent.new_child_content(filename).put(data))


def _list_children(drive_root: Any, path: str) -> list[dict]:
    """List immediate children of a folder path: [{name, path, size, modified}]."""
    parts = [p for p in path.split("/") if p]
    current = drive_root
    for seg in parts:
        children = _run(current.children.get())
        item = next((c for c in (children.value or []) if c.name == seg), None)
        if item is None:
            return []
        current = current.children.by_drive_item_id(item.id)
    children = _run(current.children.get())
    out = []
    for c in children.value or []:
        rel = f"{path.rstrip('/')}/{c.name}" if path else c.name
        out.append({
            "name": c.name,
            "path": rel,
            "size": getattr(c, "size", None),
            "modified": str(getattr(c, "last_modified_date_time", "")),
            "is_dir": bool(getattr(c, "folder", None)),
        })
    return out


__all__ = [
    "build_graph_client",
    "_drive_root",
    "_run",
    "_item_id_for_path",
    "_download_content",
    "_upload_content",
    "_list_children",
]