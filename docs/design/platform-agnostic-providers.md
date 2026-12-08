# Design outline — Cloud & Mail Platform-Agnostic Provider Layer

Status: proposed, evidence-backed (research conducted 2026-08-09).
Goal: make SIPP's email, cloud access, and user-file storage swappable across
providers (Gmail/Office365 · GCP/Azure/AWS · Google Drive/OneDrive/SharePoint)
without forking the app, and without adopting proprietary unified APIs.

---

## 1. Research findings (deep review)

### 1.1 Email — Gmail + Microsoft 365

Verified via Perplexity (2026): **no actively-maintained open-source Python
library unifies Gmail API and Microsoft Graph ("lnk" and "Zealot" do not exist
as OSS Python libs; EmailEngine is proprietary self-hosted, Unipile/Truto/
Unified.to are hosted SaaS — all excluded by the self-hosted OSS constraint).
The IMAP/SMTP-only mail libraries cannot do user-managed-app OAuth or the rich
provider-native REST surface.**

| Library | Gmail REST | MS Graph | OAuth (self-hosted) | Maintenance | Verdict |
|---|---|---|---|---|---|
| `google-api-python-client` + `google-auth-oauthlib` | ✅ | — | ✅ user-managed | Active (Google) | Use for Gmail |
| `microsoftgraph/msgraph-sdk-python` + `azure-identity` | — | ✅ mail+calendar | ✅ TokenCredential | Active (Microsoft) | Use for Office365 |
| EmailEngine (unified server) | ✅ | ✅ | ✅ | Active | Proprietary — excluded |
| lnk / Zealot | ✗ (don't exist) | ✗ | — | — | — |

**Design implication:** provider-native SDKs behind an internal `MailProvider`
interface. No third-party unified mail library exists to adopt.

### 1.2 Cloud — GCP / Azure / AWS

Verified via PyPI + GitHub live metadata (2026-07/08): the runtime cloud-storage
abstraction winner is **FSSpec** (`fsspec` 2026.7.0, `gcsfs`, `s3fs`, `adlfs`
all current, BSD-3). **Cloudbridge** 4.3.1 (Aug 2026, MIT) unifies GCP/Azure/AWS
object store + VMs and uses `ClientSecretCredential`/`BlobServiceClient` (Azure)
and `google.auth`/`service_account` (GCP) — a promising higher-level option.
**Apache Libcloud** 3.9.1 (Apr 2026, Apache-2.0) also covers GCP/Azure/AWS blob.
**LocalStack** = dev/test emulator (not runtime). **Pulumi** = IaC (out of scope
for runtime). `cloudbridge` (CloudVE) and `importlib.metadata` evidence show
these are live in 2026.

| Lib | GCP | Azure | AWS | Runtime vs IaC/emulator | Maintenance | License |
|---|---|---|---|---|---|---|
| fsspec (+gcsfs/s3fs/adlfs) | ✅ | ✅ | ✅ | Runtime storage | Active 2026.7 | BSD-3 |
| Cloudbridge | ✅ | ✅ | ✅ | Runtime (storage+VMs) | Active 4.3.1 | MIT |
| Apache Libcloud | ✅ | ✅ | ✅ | Runtime+legacy ops | Active 3.9.1 | Apache-2.0 |
| LocalStack | ~ | ~ | ✅ | Emulator | Active | Apache-2.0 |
| Pulumi | ✅ | ✅ | ✅ | IaC | Active | Apache-2.0 |

**Design implication:** FSSpec backends (gcsfs/s3fs/adlfs) as the runtime object
storage path behind our `FileStore` protocol — with Cloudbridge/Libcloud as
fallbacks if richer multi-CSP operations are ever needed.

### 1.3 File storage — Google Drive / OneDrive / SharePoint

Verified via Perplexity (2026):

- **`adlfs` is Azure Blob Storage + ADLS Gen2 only** — it does NOT support
  OneDrive or SharePoint.
- **`msgraph-sdk-python` + `azure-identity`** is the canonical, maintained way
  to OneDrive (`me/drive`) and SharePoint (`sites/{id}/drive`) — download via
  `client.me.drive.items.by_id(...).content.get()` etc. `onedrive-sharepoint-
  python-sdk` exists (wraps Graph, delegates auth to MSAL/Azure Identity) but is
  community-level.
- **`google-api-python-client`** (googleapiclient discovery build) remains the
  standard for Drive with user-managed OAuth + `auth/drive` scope. **PyDrive2**
  is maintained (DVC, fsspec `GDriveFileSystem`); **PyDrive is legacy.**
- **No widely-adopted OSS library natively unifies Drive + OneDrive + SharePoint**
  — the documented best practice is a thin internal `FileStore`-like interface
  with per-provider backends (googleapiclient / msgraph-sdk / fsspec).

**Design implication:** our existing `core/providers/storage` FileStore protocol
is already the right shape — extend it with OneDrive + SharePoint (Graph) and an
FSSpec bridge (GCS/S3/Azure-Blob) backends.

---

## 2. Proposed architecture

```
┌────────────────────────────────────────────────────────────────────────┐
│  application (agents, dashboard, modules)                                │
│  calls only the provider protocols below — no provider SDK imports       │
├────────────────────────────────────────────────────────────────────────┤
│  core/providers/mail/          MailProvider protocol                    │
│    ├── base.py                 send / fetch_messages / search / list    │
│    ├── gmail_provider.py       google-api-python-client + google-auth   │
│    ├── microsoft_provider.py   msgraph-sdk-python + azure-identity      │
│    └── factory.py              get_mail_provider("gmail"|"office365")   │
│                                                                          │
│  core/providers/storage/       FileStore protocol (exists today)        │
│    ├── base.py                 read_bytes/write_bytes/list/move/delete  │
│    ├── gdrive.py               googleapiclient (exists)                 │
│    ├── onedrive.py             NEW msgraph-sdk (me/drive)               │
│    ├── sharepoint.py           NEW msgraph-sdk (sites/{id}/drive)       │
│    ├── fsspec_bridge.py        NEW fsspec (gcsfs/s3fs/adlfs)            │
│    ├── gcs.py / s3.py          (existing)                               │
│    └── factory.py              get_storage_provider("auto"|"gdrive"|    │
│                                "onedrive"|"sharepoint"|"fsspec"|"s3")  │
│                                                                          │
│  core/providers/cloud/         runtime cloud abstraction (thin)         │
│    ├── base.py                 CloudStorage protocol ≈ FileStore ops    │
│    └── backends.py             FSSpec (gcsfs/s3fs/adlfs), Cloudbridge   │
│                                optional fallback                        │
└────────────────────────────────────────────────────────────────────────┘
```

### Provider selection / auth (IAM-friendly)
- Gmail/Drive: `google-auth-oauthlib` user-managed OAuth client (existing
  `core/google_oauth.py` + `core/mcp_oauth.py`); service-account ADC fallback.
- Office365/OneDrive/SharePoint: `azure-identity` `DefaultAzureCredential` /
  `ClientSecretCredential` / `DeviceCodeCredential` → `TokenCredential` fed to
  `GraphServiceClient`.
- Object storage: GCS service-account (ADC) via gcsfs; AWS boto3 session via
  s3fs; Azure Blob SAS/service-principal via adlfs.

### Config (config/office-config or local/office-config.json — new section)
```json
"providers": {
  "mail":    {"active": "gmail", "gmail": {}, "office365": {"tenant_id": "", "client_id": ""}},
  "storage": {"active": "gdrive", "onedrive": {}, "sharepoint": {"site_id": ""},
              "fsspec": {"gcs_bucket": "", "s3_bucket": "", "az_blob_container": ""}}
}
```

---

## 3. Migration path (non-breaking)
1. Land the new provider packages + factories + unit tests (this PR) — existing
   call sites keep using `get_storage_provider()`/direct Gmail SDKs unchanged.
2. Follow-up: point `modules/ap-checker/step1_fetch.py`, `agents/ppa_invoicing`,
   Drive-file agents, and `core/mcp_oauth` consumers at the new protocols, one
   module at a time.

---

## 4. Scope notes
- IaC (Pulumi/CloudFormation) and emulators (LocalStack) are intentionally out
  of the runtime abstraction; documented for reference.
- No proprietary unified API (EmailEngine, Unipile, Truto) is adopted — they
  violate the self-hosted OSS requirement.

## 5. Citations (sources consulted)
- Perplexity: mail-unification review (chat cfcb9f42) — msgraph-sdk-python +
  azure-identity canonical; google-api-python-client standard; no OSS unified lib.
- Perplexity: file-storage review (chat d2d90fbe) — adlfs Azure-Blog/ADLS only;
  msgraph-sdk for OneDrive/SharePoint; PyDrive2 maintained; no unified OSS lib.
- PyPI/GitHub live metadata (2026-07/08): fsspec 2026.7.0, gcsfs/s3fs/adlfs
  2026.x; Cloudbridge 4.3.1; Apache Libcloud 3.9.1; cloudbridge source shows
  azure-identity ClientSecretCredential/BlobServiceClient and google.auth paths.