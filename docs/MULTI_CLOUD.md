# Multi-Cloud Deploy Capability (GCP · AWS · Azure)

> Audience: AI coding agents. Every non-obvious claim carries a `file:line`
> or test anchor. Verify anchors against HEAD before acting on them — the
> claim is the thing to re-verify, not to trust.

## What this is

One deployment CLI (`deploy.py`, repo root) drives three fully-provisioned
cloud legs from three Pulumi programs (`infra/gcp/__main__.py`,
`infra/aws/__main__.py`, `infra/azure/__main__.py`). All three legs have been
**live-verified end to end** — a real `--action all` into a real account,
`/health` 200 through the public entry, schema verified, schedules
provisioned:

| Leg | Live-verified | Workstream | Public entry | Runtime |
|---|---|---|---|---|
| Azure | 2026-08-13 (then torn down) | W10 (PRs #117–#122, #126, #127) | Container Apps ingress FQDN | Container Apps + Jobs |
| AWS | 2026-08-14 | W12 | ALB DNS name (HTTP:80; ACM is an owner decision) | ECS Fargate + EventBridge Scheduler |
| GCP | 2026-08-14 — **current production** | W5 | Custom domain → static IP → HTTPS LB → **IAP** → Cloud Run | Cloud Run service + jobs + Cloud Scheduler |

The deployment identity, project/subscription ids, domains and passwords are
**per-deployment config** (gitignored `Pulumi.<stack>.yaml`, `config/local/`,
`.env.local`), never code. See `Pulumi.example.yaml` in each infra dir.

## deploy.py — the action surface

Dispatch: `deploy.py --stack <stack> --cloud gcp|aws|azure --action <a>`
(`deploy.py:1524-1550` region; line numbers drift — grep the action name).

| Action | GCP | AWS | Azure |
|---|---|---|---|
| `all` | up(skipCloudRun) → build → secrets → up(full) → grants → migrate → verify | same phase shape; migrate = bootstrap task | same; migrate = bootstrap job |
| `up` | pulumi up + digest pin + **deployed-image verify with refresh/retry** | pulumi up + digest pin + verify | pulumi up (image verify is a no-op — `_verify_deployed_images` returns True unconditionally for Azure) |
| `build` | docker build/push both targets to Artifact Registry + config JSONs → GCS | ECR | ACR |
| `secrets` | files + env + **value-only set uploaded** (`_GCP_VALUE_SECRETS`) + blank-version backstop | files + env + `_AWS_VALUE_SECRETS` | files + env + `_AZURE_VALUE_SECRETS` (Key Vault) |
| `migrate` | operator-side through Cloud SQL proxy **as DB_DDL_USER=postgres** | launches `sipp-db-bootstrap` ECS task, **polls to terminal state** | launches `sipp-db-bootstrap` Container Apps job, polls |
| `grants` | GCP-only (proxy + `grant_db_access.py` + readonly role) | inside bootstrap task | inside bootstrap job |
| `verify` | **hard-fails**; enumerates the config-derived job set; probes `/health` through the LB + IAP | hard-fails; polls `/health` via ALB ~4 min | hard-fails; probes `https://<fqdn>/health` |
| `halt` / `resume` | pause/resume scheduler jobs + ingress toggle; **persists `sipp:jobsPaused`** | jobsPaused → schedule state DISABLED + service scale 0 | jobsPaused → never-firing crons + ingress disable |
| `undeploy` | surgical gcloud delete (compute only, state left stale) | supported | not implemented (exit 1) |
| `destroy` | type-stack-name confirm → pulumi destroy | same | same |
| `reauth` | gcloud user + ADC refresh (account from tenant config `gcp_deploy_account`) | supported | unsupported |

**One secret-name set across all three clouds** (`_AZURE_VALUE_SECRETS =
_AWS_VALUE_SECRETS = _GCP_VALUE_SECRETS`, guard:
`tests/unit/test_deploy_secret_maps.py`, `tests/unit/test_gcp_deploy_guards.py`).

## Config-derived job lists — never hand-maintained

Each leg derives its job/schedule set from `config/office-config.json`
(`cloud_run: true` agents) through a small SDK-free module, with a parity
test. A hand-maintained literal table is the documented drift vector (GCP's
shipped a wrong invoice-run hour for months before W5 replaced it):

| Leg | Module | Test | Cron dialect |
|---|---|---|---|
| GCP | `infra/gcp/gcp_joblist.py` | `tests/unit/test_gcp_joblist.py` | 5-field unix, per-job timezone (**no UTC shift**), 0=Sunday |
| AWS | `infra/aws/aws_joblist.py` | `tests/unit/test_aws_joblist.py` | 6-field EventBridge, UTC+offset shift, 1=Sunday, `?` rules |
| Azure | `infra/azure/joblist.py` | `tests/unit/test_azure_joblist.py` | 5-field, UTC+offset shift, 0=Sunday |

Shared shape: 24 cloud-eligible agents → 21 GCP agent jobs (om_threads,
om_weekly and om_case_agent ride the om-manager job via an AGENT_MODULE container
override; `om_case_agent` added 2026-11-12, PR #239 — its 15-minute
`interval_minutes` poll is rendered by `core/schedule_cron.py` on all three
clouds) + 7 script jobs
(rag-index, warehouse-rebuild, oem-sync, kpi-compute, daily-digest,
gmail-intake-sweep, autotest). Five cloud-eligible agents are on-demand — a job
but no trigger: `debt_register`, `tax_equity`, `sale_leaseback`,
`lender_packager` and `file_renamer`. `bank_downloader` (the one desktop
agent) and `bess_sizing` never deploy — see `docs/AGENTS.md`. `cash_management`
became a cloud job on 2026-12-02 (`sipp-cash-management`, 25th at 08:20).

## Database bootstrap — three shapes, one rule

**Alembic cannot bootstrap an empty database** (the chain drifted from
canonical DDL; `docs/internal/CLOUD_SQL_MIGRATION_PLAN.md`). Every leg seeds from
either canonical `db/schema/*.sql` or a `db-restore.py` dump (dumps carry
schema + data + alembic stamps). DDL always runs as the **owner role** —
`DB_DDL_USER` (`migrations/_env_shared.py:73`); a non-owner ALTER silently
rolls back (repo-wide trap, see `CLAUDE.md`).

| Leg | Mechanism |
|---|---|
| Azure | `sipp-db-bootstrap` Container Apps job (`infra/azure/__main__.py` ~:506) runs migrations+grants+readonly+verify in-cloud as `sipp_admin` |
| AWS | `sipp-db-bootstrap` ECS task (`infra/aws/__main__.py` ~:732) — RDS is not publicly reachable, so in-VPC is the only path; `--action migrate` launches and POLLS it |
| GCP | operator-side through the Cloud SQL Auth Proxy; `action_migrate` exports `DB_DDL_USER=postgres` + per-role passwords from Secret Manager and pins `DB_HOST/DB_PORT` to the proxy; the dashboard also self-migrates on cold start with the same env injected by Pulumi (`scripts/cloud-entrypoint.sh` §9) |

Cloud SQL trap: `postgres` is **cloudsqlsuperuser, not a superuser** — after
a dump's `ALTER ... OWNER TO sipp_app`, COPY as postgres is denied unless
`GRANT sipp_app TO postgres` ran first. `db-restore.py` does this for BOTH
drop and `--no-drop` modes (`_ensure_admin_membership`; guard in
`tests/unit/test_gcp_deploy_guards.py`).

## Honest-verify doctrine

A verify that prints failures and exits 0 reads as green in CI — every leg
hard-fails now. The GCP leg additionally proves the **public path**: it mints
an ID token by impersonating the runner service account with the IAP
programmatic audience and requires `/health` 200 + `build.stale != true`
through the custom domain (`deploy.py::_gcp_iap_health_probe`). "A green test
suite does not mean the cloud works" — done is always the live smoke.

### GCP IAP programmatic access (post-2026 model)

Google-managed IAP OAuth exposes **no client id** and the IAP OAuth Admin
APIs are shut down. The accepted JWT audience is therefore config:
`sipp:iapProgrammaticClientId` in the stack config (env `IAP_CLIENT_ID`
overrides), registered idempotently into the backend's
`programmaticClients` allowlist by verify. The runner SA's own uniqueId
works as this audience. Two IAM facts with no error message pointing at
them:
- the runner SA needs `roles/iap.httpsResourceAccessor` on the backend;
- **IAP's service agent needs `roles/run.invoker` on the Cloud Run service**
  (`infra/gcp/__main__.py` `iap-agent-invoker`) — without it every
  IAP-admitted request, browser included, gets Cloud Run's 403.

## Destroy-proofing and teardown

- Data stores refuse accidental destruction: GCP `sipp:dbDeletionProtection`
  (default true), AWS `sipp:rdsDeletionProtection` + final snapshot, GCS/S3
  buckets non-force-destroy. Registries: ECR `force_delete` on AWS; GCP's
  Artifact Registry must be emptied by hand before destroy.
- **The GCP static IP `sipp-dashboard-ip` is the DNS anchor** — the external
  A-record (registrar-managed, outside the repo) points at it. It is
  declared at TOP LEVEL with `protect=True` (`infra/gcp/__main__.py` ~:78) so
  no compute-phase up can delete it; teardown preserves it via
  `pulumi state delete` and rebuilds re-adopt it with `pulumi import`.
  Because DNS never changes, the managed cert re-provisions in minutes.
- Full-teardown runbook (both routes — with and without the original
  `PULUMI_CONFIG_PASSPHRASE`): see the W5 entries in `docs/internal/DECISIONS.md`
  (2026-08-14) and `docs/DEPLOYMENT.md`.

## Live-run failure classes worth knowing before any deploy

Each was found by a real run, never by mocked tests, and each now has a
failure-first guard:

| Class | Lesson | Guard |
|---|---|---|
| Persisted `skipCloudRun=true` | `pulumi up --config k=v` writes the stack file; later ups silently skip compute | reset explicitly in `action_up` |
| Placeholder SecretVersions | a Pulumi-published "placeholder" became `latest` and destroyed real DB passwords | program creates containers only; `_gcp_assert_boot_secrets` blocks the full up |
| Silent empty seeding | Secret Manager rejects empty payloads; ignoring the exit code reported 13 seeds that never happened | blank (`"\n"`) payload + hard-fail; `test_secret_version_backstop_is_checked_and_nonempty` |
| Error-state caching | Cloud Run services AND jobs created while secret refs were unresolvable stay broken after the secrets exist | roll with a no-op env update (`--action refresh` for the service) |
| Inherited DB env | `DB_HOST`/`DB_PORT` from `.env.local` silently pointed cloud DB ops at the local stack | grants/migrate/verify pin `127.0.0.1:5432` |
| Verify-reads-green | GCP verify returned 0 whatever it found | hard-fail + IAP probe; `test_gcp_verify_exits_nonzero_when_nothing_is_deployed` |

## Runtime cloud-awareness

Containers carry `CLOUD_PLATFORM` (azure/aws; unset = gcp/local) —
`scripts/cloud-entrypoint.sh` gates self-migration on it, and
`dashboard/blueprints/ops.py` answers 501 for on-demand runs where the
launch path is not wired. `DEPLOY_PROFILE` (local|cloud) decides which agents
the LOCAL scheduler registers — see `docs/AGENTS.md` and
`config/deploy.*.json`.
