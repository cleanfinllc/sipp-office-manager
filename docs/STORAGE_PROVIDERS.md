# Storage Providers — Multi-Backend File Storage Layer

> Audience: AI coding agents. Every non-obvious claim carries a `file:line` or test anchor.
> No tenant identity appears here — real folder names, site IDs and domains live in
> `config/local/` (gitignored). Placeholders like `<base-folder>` mean "whatever
> `tenant.json` says".

## What this layer is

One synchronous protocol — `FileStore` (`core/providers/storage/base.py:8`) — over five
interchangeable backends: Google Drive, GCS, S3, OneDrive, SharePoint (plus an fsspec
bridge). Agents say `store.write_bytes("Invoices/Inbox/x.pdf", data)` and never know
which cloud holds the file. Selection is per-deployment via
`get_storage_provider(config)` (`core/providers/storage/factory.py:23`).

```mermaid
flowchart TD
    A[Agent code] -->|"paths relative to storage root,<br/>forward slashes"| B[FileStore protocol<br/>core/providers/storage/base.py]
    B --> F{get_storage_provider<br/>factory.py:23}
    F --> GD[GDriveFileStore<br/>gdrive.py]
    F --> GCS[GCSFileStore<br/>gcs.py]
    F --> S3[S3FileStore<br/>s3.py]
    F --> OD[OneDriveFileStore<br/>onedrive.py]
    F --> SP[SharePointFileStore<br/>sharepoint.py]
    F --> FS[FSSpecBridge<br/>fsspec_bridge.py]
    OD --> GB[_graph_base.py<br/>async msgraph SDK behind<br/>a persistent-loop bridge]
    SP --> GB
    GD --> AUTH[google_delegation.py /<br/>google_oauth.py]
```

## Provider selection

`get_storage_provider(config)` respects an explicit `config["backend"]`, otherwise runs
auto-detection (`factory.py:91-136`):

| Priority (auto) | Backend | Trigger | Anchor |
|---|---|---|---|
| 1 | S3 | `S3_BUCKET` env (or `config["s3_bucket"]`) | `factory.py:94` |
| 2 | GCS | Cloud Run env (`K_SERVICE`/`K_JOB`/`CLOUD_RUN`/`CLOUD_PLATFORM`) **and** `GCS_BUCKET` | `factory.py:101` |
| 2b | GDrive | Cloud Run env but no `GCS_BUCKET` | `factory.py:110` |
| 3 | SharePoint | `SHAREPOINT_SITE_ID` set | `factory.py:117` |
| 4 | OneDrive | `ONEDRIVE_ENABLED` set | `factory.py:126` |
| 5 (default) | GDrive | everything else — local dev has **no local-filesystem backend** | `factory.py:132` |

### Config keys (all optional unless noted)

| Key | Backend | Source of default | Anchor |
|---|---|---|---|
| `backend` | — | `"auto"` | `factory.py:53` |
| `gdrive_base_folder` | GDrive | `tenant.json -> gdrive_base_folder` via `config_loader.get_config("tenant")` | `factory.py:7-13` |
| `gdrive_base_folder_id` | GDrive | `GDRIVE_BASE_FOLDER_ID` env, then config, then `tenant.json` | `factory.py:59` |
| `s3_bucket` / `s3_prefix` | S3 | `S3_BUCKET` env / `"files"` | `factory.py:64-65` |
| `gcs_bucket` / `gcs_prefix` | GCS | `GCS_BUCKET` env / `"files"` | `factory.py:104-107` |
| `sharepoint_site_id` | SharePoint | `SHAREPOINT_SITE_ID` env; **required**, raises without it | `factory.py:76-78` |
| `sharepoint_base_folder` / `onedrive_base_folder` | Graph | `""` (drive root) | `factory.py:71,81` |
| `fsspec_backend` / `fsspec_root` | fsspec | `"s3"` / `""` | `factory.py:84-89` |

Never read `config/tenant.json` with a direct `open()` — the tracked copy holds
`CHANGE_ME` placeholders; `config_loader` resolves `config/local/` first (CLAUDE.md,
"Never open a config path directly").

## The FileStore interface

Abstract surface (`base.py`): `read_bytes` / `write_bytes` (+ derived
`read_text/write_text/read_json/write_json`), `list_files(path, pattern, recursive)`,
`list_folders`, `exists`, `makedirs`, `move(src_path, dst_folder) -> new_path`,
`delete` (files only), `download_to_temp` (caller deletes the temp file,
`base.py:86-101`).

All paths are **provider-relative, forward-slash**, rooted at the configured base
(`base.py:15-16`).

### Per-backend semantics

| Operation | GDrive | GCS | S3 | OneDrive / SharePoint |
|---|---|---|---|---|
| `write_bytes` | update-if-exists else create; auto-`makedirs` parents; MIME from extension (`gdrive.py:297-332`) | writes a zero-byte `application/x-directory` parent marker first (`gcs.py:42-50`) | plain object write, no markers (`s3.py:61`) | walks/creates each folder segment, then PUT content — replace by item id, create via colon-path `:/{name}:/content` (`_graph_base.py:392-415`) |
| `read_bytes` | resolve path → file id → chunked media download (`gdrive.py:284`) | `FileNotFoundError` if blob missing (`gcs.py:36-39`) | `FileNotFoundError` if key missing (`s3.py:54-57`) | path walk → content stream; `FileNotFoundError` on any missing segment (`_graph_base.py:378-389`) |
| `exists` | folder first, then file (`gdrive.py:393-397`) | blob existence only | `fs.exists` | path resolves to a real drive-item id (`_graph_base.py:362-375`) |
| `makedirs` | creates each missing segment (`gdrive.py:399`) | zero-byte folder marker (`gcs.py:104`) | **no-op** — S3 paths exist by writing (`s3.py:130-131`) | POST folder DriveItem per segment, `conflictBehavior: replace` (`onedrive.py:101`, `_graph_base.py:27-42`) |
| `move` | `addParents`/`removeParents` update; warns if old parent unknown (`gdrive.py:419-451`) | copy + delete (`gcs.py:111-121`) | `fs.mv` (`s3.py:133`) | PATCH the **source** item with the destination's `parentReference` — an earlier version patched the destination with itself and moved nothing (`onedrive.py:114-134`) |
| `delete` | raises `FileNotFoundError` if missing (`gdrive.py:453`) | silent if missing | silent if missing | silent if missing (`onedrive.py:136-141`) |
| `list_files` | Drive query, paginated (`pageSize=1000` + `nextPageToken`, `gdrive.py:248-261`); optional `modified_after` server-side filter | `delimiter="/"` listing, skips folder markers | `fs.ls` / `fs.find`; extra `modified_after` kwarg (`s3.py:68`) | children listing + client-side `fnmatch` (`onedrive.py:76-91`) |

Note the signature drift: `recursive` and `modified_after` are not uniform across
backends (GCS `list_files` has neither, `gcs.py:66`). Code that needs them must know
its backend or feature-test.

## Google Drive auth paths

`GDriveFileStore._build_service()` (`gdrive.py:97-167`) resolves credentials in order:

| Order | Credential | Condition | Why |
|---|---|---|---|
| 0 | Domain-wide delegation (SA impersonates a user) | `is_drive_delegation_enabled()` — `drive_auth`/`DRIVE_AUTH`, defaulting to whatever `gmail_auth` says (`core/google_delegation.py:62-77`) | Borrows the user's Drive quota; **no token files at all** (`gdrive.py:106-121`) |
| 1 | `GDRIVE_OAUTH_TOKEN_FILE` env | file exists | agent-specific OAuth token |
| 2 | `credentials/gdrive-token.json` | file exists | shared OAuth token from `setup/auth-gdrive.py` |
| 3 | `GOOGLE_APPLICATION_CREDENTIALS` SA key | file exists | shared drives / read-only |
| 4 | `credentials/sipp-runner-key.json` | file exists | local-dev SA key |
| 5 | `google.auth.default()` | fallback | Cloud Run attached SA |

Load-bearing details:

- A **non-impersonating** service account has no Drive storage quota — uploads fail
  with `storageQuotaExceeded`, which is why OAuth tokens outrank SA keys
  (`gdrive.py:123-132`).
- Scope is full `drive`, not `drive.file` — the folders and PDFs pre-exist and were
  not created by this app (`gdrive.py:117-118,148-149`).
- Delegation subject resolution is the ONE resolver shared with mail:
  `google_delegation.mailbox_for_purpose` (`core/google_delegation.py:102-148`).
- Shared Drive vs My Drive folder is auto-detected via `drives.get()`
  (`gdrive.py:67-73`); listing kwargs switch between `corpora="drive"` and
  `corpora="allDrives"` (`gdrive.py:75-95`).
- Name-based folder search can miss items shared from another user's My Drive; the
  fallback enumerates the parent's children and matches by name (`gdrive.py:169-197`).

Interactive token minting goes through `core/google_oauth.run_consent_flow`
(`core/google_oauth.py:57`): headless environments **refuse** with the fix-it command
instead of hanging (`google_oauth.py:77-82`); WSL2 uses a paste-the-redirect-URL flow
because localhost callbacks don't reach the WSL VM (`google_oauth.py:87-106`).

## Microsoft Graph backends (OneDrive / SharePoint)

Both are thin wrappers over `_graph_base.py`; only the drive addressing differs.
This layer was **completely non-functional under mocks for months** — four defects
surfaced the first live afternoon (CLAUDE.md § "Microsoft Graph — Mocks Cannot
Validate This Layer"; storage items are 1, 3, 4). The rules below are all
live-verified.

### Addressing model

| Mode | Endpoint | Works with | Anchor |
|---|---|---|---|
| `user_id` | `/users/{upn-or-id}/drive` | app-only or delegated | `_graph_base.py:280-295` |
| `site_id` | `/sites/{id}/drive` | app-only or delegated | same |
| neither | `/me/drive` | **delegated only** — app-only gets `400 /me request is only valid with delegated authentication flow` | same |

- `me.drive` / `sites.by_site_id(x).drive` are `DriveRequestBuilder`s whose entire
  surface is `get()` — **`root` does not live there**. The real sequence: resolve the
  Drive resource, then address `drives.by_drive_id(<id>)` (`_graph_base.py:297-313`).
- The drive id is cached per `(client, site_id, user_id)` — it is stable for a
  credential's lifetime, and re-resolving would add a round trip to every path op
  (`_graph_base.py:277,310-335`).
- **Item builders cannot be chained.** `children.by_drive_item_id(...)` is really
  `by_drive_item_id1` and returns a reduced builder (only `get` + `content` — no
  `children`/`patch`/`delete`); `root` has no `children`. Every hop re-addresses from
  the drive via the `_DriveItem` wrapper; `"root"` is itself a valid item id
  (`_graph_base.py:207-229`).
- New files are created by **PUT** to the colon-path
  `/items/{parent}:/{name}:/content` (via the `with_url` escape hatch —
  `_graph_base.py:247-261`); POSTing a DriveItem with a `file` facet does not create
  a file (`_graph_base.py:407-415`). Folders ARE created by POSTing a DriveItem.
- **Kiota bodies must be typed model objects.** A plain dict raises
  `AttributeError: 'dict' object has no attribute 'serialize'`; extension keys like
  `@microsoft.graph.conflictBehavior` ride in `additional_data`
  (`_graph_base.py:27-42`).
- Client construction is lazy; without the SDK installed you get a sentinel that
  raises a clear error on **use**, not on import (`_graph_base.py:69-93`).
  Credentials default to `azure.identity.DefaultAzureCredential`
  (`_graph_base.py:83-86`).

### The async bridge (`_run`) — threading rules

The msgraph SDK is fully async; `FileStore` is sync. `_run(coro)` submits to **one
persistent event loop on a dedicated daemon thread** (`graph-bridge-loop`) via
`run_coroutine_threadsafe` and blocks for the result (`_graph_base.py:96-174`).
Both halves are scar tissue (OPEN_WORK.md §11d):

| Rule | Why | Anchor |
|---|---|---|
| One loop, never closed | `GraphServiceClient` holds an httpx pool bound to the first loop that used it; per-call `asyncio.run` made the **second** Graph call die with `RuntimeError: Event loop is closed` | `_graph_base.py:105-120` |
| Loop lives on its own thread | `run_until_complete` on the calling thread can't start when that thread already runs someone else's loop — pytest-playwright's session loop broke 19 Graph tests that pass alone | `_graph_base.py:122-130`; OPEN_WORK.md §11d |
| The ONLY refusal: re-entry from the bridge's own loop | submitting to a loop then blocking that loop deadlocks; keyed on `threading.current_thread() is _LOOP_THREAD`, nothing broader | `_graph_base.py:167-173` |
| Tests must drive the real `_run` | tests that substituted `asyncio.run(...)` reintroduced the exact fragility the bridge removes | CLAUDE.md § Testing; pinned by `test_provider_abstractions.py` (`..._refuses_a_call_from_inside_its_own_loop`, `..._works_while_an_unrelated_loop_runs_in_this_thread`, `..._loop_runs_off_the_calling_thread`) |

## Path conventions

| Backend | Physical root of provider-relative path `""` |
|---|---|
| GDrive | the folder named by `tenant.json -> gdrive_base_folder` (or pinned by `gdrive_base_folder_id` for shared drives), `gdrive.py:30-50` |
| GCS | `gs://<bucket>/<prefix>/` — prefix defaults to `files` (`gcs.py:24-32`) |
| S3 | `s3://<bucket>/<prefix>/` — prefix defaults to `files` (`s3.py:27-40`) |
| OneDrive | `/users/{user_id}/drive` root, under optional `base_folder` (`onedrive.py:61-66`) |
| SharePoint | the site's default document library root, under optional `base_folder` (`sharepoint.py:58-62`) |

The agent-facing folder layout (invoice inboxes, per-entity PPA billing folders, bank
statement folders) is **derived from config**, never hardcoded:
`tests/storage/test_gdrive_access.py:69-121` builds its expected paths from
`entities.json` legal names and `bank-config.json` `statements_dir` — the earlier
frozen sanitized list made the whole Drive suite silently skip forever (CLAUDE.md
§ Testing, "It was 61").

## Failure modes and guards

| Failure | Symptom | Guard / fix | Anchor |
|---|---|---|---|
| App-only credential addressing `/me` | `400 /me request is only valid with delegated authentication flow` | pass `user_id`/`site_id`; error hint names the fix | `_graph_base.py:326-333`; `test_graph_live.py:26-37` |
| Per-call `asyncio.run` | second Graph call: `Event loop is closed` | persistent bridge loop | `_graph_base.py:105-120` |
| dict body to Kiota | `'dict' object has no attribute 'serialize'` | typed `_folder_body`/`_move_body`; fakes reject dict bodies | `_graph_base.py:27-55`; `tests/unit/test_provider_abstractions.py` |
| Chained item builders | `AttributeError` / walk stops at depth 1 | `_DriveItem` re-addresses every hop from the drive | `_graph_base.py:207-229` |
| Graph `move` patching the wrong item | file never moves, silently | PATCH the SOURCE with dest `parentReference` | `onedrive.py:114-134`; `test_graph_live.py:69-76` |
| `exists()` permanently False | request-builder id returned instead of the drive-item id | `_item_id_for_path` captures ids from items only | `_graph_base.py:362-375`; `test_graph_live.py:62-66` |
| SA upload to Drive without impersonation | `storageQuotaExceeded` | credential priority: delegation / OAuth before SA keys | `gdrive.py:106-132` |
| OAuth consent in a container | hang forever | `is_headless()` refuses with the refresh command | `google_oauth.py:77-82` |
| Fakes written to match the code | months of green tests over non-functional code | fakes mirror the **real SDK surfaces**, introspected shapes recorded in comments; run `tests/live/test_graph_live.py` after any `_graph_base.py` change | `tests/unit/test_provider_abstractions.py`; CLAUDE.md § Microsoft Graph |
| Listing capped at one page | old items starved forever | GDrive paginates with `nextPageToken`; Graph pagination pinned live with 60 files | `gdrive.py:248-261`; `test_graph_live.py:91-96` |

## Where to change what

| Task | Touch |
|---|---|
| Add a storage backend | new module in `core/providers/storage/` implementing `FileStore` (`base.py:8`); wire an explicit branch + auto-mode rule in `factory.py:23`; add fakes to `tests/unit/test_provider_abstractions.py` that mirror the real SDK surface; add/extend a live suite (the Graph lesson: mocked-only coverage here proves nothing) |
| Change how the Drive base folder resolves | `factory.py:7-21` + `tenant.json` keys `gdrive_base_folder` / `gdrive_base_folder_id`; never hardcode a folder name |
| Change Drive auth order | `gdrive.py:_build_service` (`gdrive.py:97`); delegation toggles live in `core/google_delegation.py:62-77` |
| Anything in Graph plumbing (`_graph_base.py`) | run `tests/live/test_graph_live.py` afterwards — set `TEST_GRAPH_USER=<upn>` or `TEST_GRAPH_SITE_ID=<id>` for app-only creds (`test_graph_live.py:24-53`) |
| Add an agent folder path | derive it from config (`entities.json`, module `bank-config.json`), and extend the derived lists in `tests/storage/test_gdrive_access.py:69-154` — never a literal path |
| Touch the sync/async bridge | `_graph_base.py:96-174`; keep the three bridge-pinning tests in `test_provider_abstractions.py` green; never reintroduce per-call `asyncio.run` or a whole-loop refusal |
