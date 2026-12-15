"""SIPP Office Manager — Azure infrastructure via Pulumi (Azure Native)."""
from __future__ import annotations

import sys
from pathlib import Path

import pulumi
import pulumi_azure_native as azure

# Same-dir SDK-free helpers (names.py) and the repo root (for infra/azure/
# joblist.py, PR 3) must be importable when Pulumi runs this file directly.
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from names import azure_name  # noqa: E402
from joblist import SCRIPT_JOBS, cloud_jobs, load_agents  # noqa: E402

# ── Config ────────────────────────────────────────────────────────────────────
cfg         = pulumi.Config("sipp")
tenant_id   = cfg.get("tenantId") or "sipp"      # customer slug used in names
location    = cfg.get("location") or "eastus"
db_password = cfg.require_secret("dbPassword")
# AAD context comes from the ambient `az login`, NOT config. The previous
# cfg.require("subscriptionId") hard-failed before reaching Azure and labelled
# a subscription id as a tenant id (Pulumi.yaml described it as "AAD tenant").
client_cfg = azure.authorization.get_client_config()
# Escape hatch for cross-tenant deploys; default = the ambient login's tenant.
kv_tenant_id = cfg.get("keyVaultTenantId") or client_cfg.tenant_id
# Deployer principal object id — used for the KV write policy (PR 2). The old
# AZURE_CLIENT_ID fallback was wrong: that is an *application* id, not an
# *object* id.
deployer_object_id = cfg.get("deployerObjectId") or client_cfg.object_id

# Read up front so the config surface is explicit in one place; consumed by
# PR 3 (jobs), PR 4 (databases) and PR 5 (deploy.py).
jobs_paused              = cfg.get_bool("jobsPaused") or False
seed_secret_placeholders = cfg.get_bool("seedSecretPlaceholders")
if seed_secret_placeholders is None:
    seed_secret_placeholders = True
dashboard_image_digest   = cfg.get("dashboardImageDigest")
jobs_image_digest        = cfg.get("jobsImageDigest")
db_admin_user            = cfg.get("dbAdminUser") or "sipp_admin"
schedule_utc_offset_hours = cfg.get_int("scheduleUtcOffsetHours")
if schedule_utc_offset_hours is None:
    schedule_utc_offset_hours = 8
log_level                = cfg.get("logLevel") or "INFO"
# deploy.py --action all phase 1 sets sipp:skipCloudRun=true so the base infra
# (RG, ACR, KV, DB, CAE) can be provisioned BEFORE any image exists — Container
# Apps validates image accessibility at create, so an app/job referencing
# :latest in an empty ACR fails the whole `pulumi up`. Mirrors infra/gcp.
skip_cloud_run           = cfg.get_bool("skipCloudRun") or False

rg_name = f"sipp-{tenant_id}-rg"

# ── Resource Group ─────────────────────────────────────────────────────────────
rg = azure.resources.ResourceGroup("sipp-rg",
    resource_group_name=rg_name,
    location=location,
)

# ── Azure Container Registry ──────────────────────────────────────────────────
acr = azure.containerregistry.Registry("sipp-acr",
    resource_group_name=rg.name,
    location=rg.location,
    registry_name=azure_name("sipp", tenant_id, "acr", 50, alnum_only=True),
    sku=azure.containerregistry.SkuArgs(name="Basic"),
    admin_user_enabled=True,
)

acr_creds = pulumi.Output.all(rg.name, acr.name).apply(
    lambda args: azure.containerregistry.list_registry_credentials(
        resource_group_name=args[0],
        registry_name=args[1],
    )
)
acr_login_server = acr.login_server

# ── Managed Identity ──────────────────────────────────────────────────────────
identity = azure.managedidentity.UserAssignedIdentity("sipp-identity",
    resource_group_name=rg.name,
    location=rg.location,
    resource_name_="sipp-runner",
)

# ── Azure Key Vault ──────────────────────────────────────────────────────────
kv = azure.keyvault.Vault("sipp-kv",
    resource_group_name=rg.name,
    location=rg.location,
    vault_name=azure_name("sipp", tenant_id, "kv", 24),
    properties=azure.keyvault.VaultPropertiesArgs(
        tenant_id=kv_tenant_id,   # AAD tenant id from ambient `az login`
        # Explicit: a subscription policy flipping this default silently
        # converts every access policy into a no-op.
        enable_rbac_authorization=False,
        sku=azure.keyvault.SkuArgs(
            family="A",
            name=azure.keyvault.SkuName.STANDARD,
        ),
        access_policies=[
            # The job/dashboard identity can READ secrets (KV references).
            azure.keyvault.AccessPolicyEntryArgs(
                tenant_id=kv_tenant_id,
                object_id=identity.principal_id,
                permissions=azure.keyvault.PermissionsArgs(
                    secrets=["get", "list", "set"],
                ),
            ),
            # The deployer principal (ambient `az login`) can WRITE — without
            # this, deploy.py's `az keyvault secret set` is denied. The old
            # AZURE_CLIENT_ID fallback was an app id, not an object id.
            azure.keyvault.AccessPolicyEntryArgs(
                tenant_id=kv_tenant_id,
                object_id=deployer_object_id,
                permissions=azure.keyvault.PermissionsArgs(
                    secrets=["get", "list", "set", "delete", "purge"],
                ),
            ),
        ],
    ),
)

# ── Key Vault secrets + Container Apps secret helpers ──────────────────────────
# Secret names mirror infra/gcp/__main__.py `_SECRET_NAMES` / `_common_job_secrets`
# verbatim — that is exactly what scripts/cloud-entrypoint.sh consumes.
_KV_SECRET_NAMES = [
    "pt-token", "tesla-client-id", "tesla-client-secret", "tesla-refresh-token",
    "enphase-api-key", "enphase-client-id", "enphase-client-secret", "enphase-refresh-token",
    "db-password", "gemini-api-key", "google-credentials",
    "token-om", "token-ar", "token-ap", "token-invoicing", "token-cash",
    "gdrive-token", "qbo-creds", "plaid-tokens", "plaid-config",
    "sunwest-creds", "sunwest-master-pwd", "ae-credentials", "incorp-credentials",
    "dashboard-secret-key", "dashboard-api-key", "mcp-powertrack-tokens",
    "db-postgres-password", "db-readonly-password",
    "eia-api-key",
]

# NB: azure.keyvault.Secret manages the secret's *value*, so a second `pulumi up`
# after `deploy.py secrets` (az keyvault secret set) would reset every real
# credential back to the seed value. `ignore_changes` on `properties.value` is
# LOAD-BEARING and has no GCP analogue: on GCP Pulumi manages a SecretVersion and
# deploy.py adds a newer one that version=latest picks up; here the value is
# written by the data plane and must never be diffed back. No mocked test catches
# this — the live check is handover smoke step 4 (second `pulumi up`, re-check).
kv_secrets: dict[str, azure.keyvault.Secret] = {}
for _sname in _KV_SECRET_NAMES:
    kv_secrets[_sname] = azure.keyvault.Secret(f"secret-{_sname}",
        resource_group_name=rg.name,
        vault_name=kv.name,
        secret_name=_sname,
        properties=azure.keyvault.SecretPropertiesArgs(
            value="placeholder" if seed_secret_placeholders else "",
        ),
        opts=pulumi.ResourceOptions(ignore_changes=["properties.value"]),
    )

# Shared secret-backed env contract — mirrors infra/gcp/__main__.py:221-243.
_COMMON_JOB_SECRETS = [
    ("PT_TOKEN",                  "pt-token"),
    ("TESLA_CLIENT_ID",           "tesla-client-id"),
    ("TESLA_CLIENT_SECRET",       "tesla-client-secret"),
    ("TESLA_REFRESH_TOKEN",       "tesla-refresh-token"),
    ("ENPHASE_API_KEY",           "enphase-api-key"),
    ("ENPHASE_CLIENT_ID",         "enphase-client-id"),
    ("ENPHASE_CLIENT_SECRET",     "enphase-client-secret"),
    ("ENPHASE_REFRESH_TOKEN",     "enphase-refresh-token"),
    ("SECRET_EIA_API_KEY",        "eia-api-key"),
    ("DB_PASSWORD",               "db-password"),
    ("GEMINI_API_KEY",            "gemini-api-key"),
    ("GOOGLE_CREDENTIALS_JSON",   "google-credentials"),
    ("SECRET_GMAIL_TOKEN_OM",     "token-om"),
    ("SECRET_GMAIL_TOKEN_AP",     "token-ap"),
    ("SECRET_GMAIL_TOKEN_AR",     "token-ar"),
    ("SECRET_GMAIL_TOKEN_INVOICING", "token-invoicing"),
    ("SECRET_GMAIL_TOKEN_CASH",   "token-cash"),
    ("SECRET_GDRIVE_TOKEN",       "gdrive-token"),
    ("SECRET_QBO_CREDS",          "qbo-creds"),
    ("SECRET_PLAID_TOKENS",       "plaid-tokens"),
    ("SECRET_PLAID_CONFIG",       "plaid-config"),
    ("SECRET_SUNWEST_CREDS",      "sunwest-creds"),
    ("SUNWEST_MASTER_PWD",        "sunwest-master-pwd"),
    ("AE_CREDENTIALS",            "ae-credentials"),
    ("INCORP_CREDS",              "incorp-credentials"),
    ("SECRET_MCP_POWERTRACK_TOKENS", "mcp-powertrack-tokens"),
]

# Dashboard-only extras (infra/gcp/__main__.py:287-293).
_DASHBOARD_SECRETS = [
    ("DASHBOARD_SECRET_KEY", "dashboard-secret-key"),
    ("DASHBOARD_API_KEY",    "dashboard-api-key"),
    ("DB_READONLY_PASSWORD", "db-readonly-password"),
]

def _kv_secret_ref(secret_name: str) -> azure.app.SecretArgs:
    """A Container App secret backed by a Key Vault secret.

    Requires the user-assigned identity on the app/job (PR 2) and the KV
    access policy granting that identity `get`. Fails at deploy time, not run
    time, when either is missing.
    """
    return azure.app.SecretArgs(
        name=secret_name,
        key_vault_url=kv_secrets[secret_name].properties.secret_uri,
        identity=identity.id,
    )

def _sec_env(env_var: str, secret_name: str) -> azure.app.EnvironmentVarArgs:
    """Secret-backed env var: secret_ref references a SecretArgs.name."""
    return azure.app.EnvironmentVarArgs(name=env_var, secret_ref=secret_name)

_KV_SECRET_ARGS = [_kv_secret_ref(name) for name in _KV_SECRET_NAMES]
_SEC_ENVS = [_sec_env(env, name) for env, name in _COMMON_JOB_SECRETS]
_DASHBOARD_SEC_ENVS = [_sec_env(env, name) for env, name in _DASHBOARD_SECRETS]
_DASHBOARD_SEC_ENVS.append(
    azure.app.EnvironmentVarArgs(name="DB_READONLY_USER", value="sipp_readonly")
)


# ARM expects identity.userAssignedIdentities to be a MAP {id: {}}, not the
# array the SDK's Sequence form serializes to. The ContainerApps API tolerated
# the array; the Jobs API did not (live finding 2026-08-12 — job create failed
# with "Unable to get value using Managed identity ... timeout after 5s").
# Resolve the map at runtime so the provider receives the ARM-correct shape.
_uami_identity_map = identity.id.apply(lambda _id: {_id: {}})

# ── Azure Blob Storage ─────────────────────────────────────────────────────────
storage_account = azure.storage.StorageAccount("sipp-storage",
    resource_group_name=rg.name,
    location=rg.location,
    account_name=azure_name("sipp", tenant_id, "st", 24, alnum_only=True),
    sku=azure.storage.SkuArgs(name=azure.storage.SkuName.STANDARD_LRS),
    kind=azure.storage.Kind.STORAGE_V2,
)

blob_container = azure.storage.BlobContainer("sipp-data",
    resource_group_name=rg.name,
    account_name=storage_account.name,
    container_name="sipp-data",
    public_access=azure.storage.PublicAccess.NONE,
)

# ── Azure Database for PostgreSQL (Flexible Server) ───────────────────────────
# NB: in pulumi-azure-native v3 the Flexible Server resource class is
# `dbforpostgresql.Server` — `FlexibleServer` does not exist in v3 (the legacy
# Single Server offering is `SingleServer`). This was an import-time crash.
pg_server = azure.dbforpostgresql.Server("sipp-db",
    resource_group_name=rg.name,
    location=rg.location,
    server_name=azure_name("sipp", tenant_id, "db", 63),
    # Owner decision 2026-08-12 (3): split the admin login. Flexible Server
    # has no superuser — making the app role the administrator would grant it
    # database/role-creation rights and break grant_db_access.py + the
    # read-only role. sipp_app is bootstrapped as an ordinary login by the
    # sipp-db-bootstrap job.
    administrator_login=db_admin_user,
    administrator_login_password=db_password,
    sku=azure.dbforpostgresql.SkuArgs(
        name="Standard_B1ms",
        tier=azure.dbforpostgresql.SkuTier.BURSTABLE,
    ),
    storage=azure.dbforpostgresql.StorageArgs(storage_size_gb=32),
    version=azure.dbforpostgresql.PostgresMajorVersion.POSTGRES_MAJOR_VERSION_15,
    backup=azure.dbforpostgresql.BackupArgs(
        backup_retention_days=7,
        geo_redundant_backup=azure.dbforpostgresql.GeoRedundantBackup.DISABLED,
    ),
    high_availability=azure.dbforpostgresql.HighAvailabilityArgs(
        mode=azure.dbforpostgresql.PostgreSqlFlexibleServerHighAvailabilityMode.DISABLED,
    ),
    availability_zone="1",
)

for _db in ["om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"]:
    azure.dbforpostgresql.Database(f"db-{_db}",
        resource_group_name=rg.name,
        server_name=pg_server.name,
        database_name=_db,
        charset="UTF8",
        collation="en_US.utf8",
    )

# pgvector — office_manager_db declares rag_documents.embedding vector(768),
# so the `vector` extension must be AVAILABLE on the server. The azure.extensions
# server parameter controls availability (owner decision 2026-08-12: enable it;
# this triggers a server restart). The bootstrap job then runs
# CREATE EXTENSION vector per database before the migration chain.
azure.dbforpostgresql.Configuration("pg-vector-ext",
    resource_group_name=rg.name,
    server_name=pg_server.name,
    configuration_name="azure.extensions",
    # source=user-override is required: Azure rejects the create without it
    # ("Invalid value given for parameter Source is invalid.").
    source="user-override",
    value="vector",
)

# Allow all Azure services to connect (for Container Apps → Postgres)
azure.dbforpostgresql.FirewallRule("allow-azure-services",
    resource_group_name=rg.name,
    server_name=pg_server.name,
    firewall_rule_name="AllowAzureServices",
    start_ip_address="0.0.0.0",
    end_ip_address="0.0.0.0",
)

# ── Container Apps Environment ────────────────────────────────────────────────
cae = azure.app.ManagedEnvironment("sipp-cae",
    resource_group_name=rg.name,
    location=rg.location,
    environment_name=f"sipp-{tenant_id}-env",
)

# Image references. Default to the mutable :latest tag; when deploy.py has
# pinned sipp:dashboardImageDigest / sipp:jobsImageDigest, build the digest
# reference — same construction as infra/gcp/__main__.py:33-36. Without the
# pin a code-only rebuild produces no Pulumi diff and no new revision rolls.
dashboard_img = acr_login_server.apply(
    lambda s: f"{s}/dashboard@{dashboard_image_digest}" if dashboard_image_digest
    else f"{s}/dashboard:latest"
)
jobs_img = acr_login_server.apply(
    lambda s: f"{s}/jobs@{jobs_image_digest}" if jobs_image_digest
    else f"{s}/jobs:latest"
)

pg_host = pg_server.fully_qualified_domain_name

# Runtime env contract is db/connection.py's DB_* set (DB_HOST / DB_PORT /
# DB_USER / DB_PASSWORD / DB_SSLMODE). The previous POSTGRES_* names were read
# by nothing in the codebase — the first DB access fell back to SQLite and died
# on a missing .db file. DB_PASSWORD is a Container Apps secret referenced by
# name; PR 2 re-backs it with Key Vault + the managed identity.
# CLOUD_PLATFORM is the single runtime flag (gcp | azure | aws | unset = local).
# CLOUD_RUN is deliberately NOT set: it made dashboard/blueprints/ops.py route
# every "Run agent" button into google.auth.default() (500 on Azure). Every
# generic cloud check now accepts CLOUD_PLATFORM too.
_COMMON_ENV = pulumi.Output.all(
    pg_host, kv.name, identity.client_id
).apply(lambda args: [
    azure.app.EnvironmentVarArgs(name="DB_HOST",             value=args[0]),
    azure.app.EnvironmentVarArgs(name="DB_PORT",             value="5432"),
    azure.app.EnvironmentVarArgs(name="DB_USER",             value="sipp_app"),
    azure.app.EnvironmentVarArgs(name="LOG_LEVEL",           value=log_level),
    azure.app.EnvironmentVarArgs(name="AZURE_KEY_VAULT_NAME",  value=args[1]),
    # DefaultAzureCredential does NOT find a user-assigned identity on its own:
    # without a client id, ManagedIdentityCredential requests a token for the
    # (non-existent) system-assigned identity and fails. AZURE_CLIENT_ID is the
    # documented env selector for the UAMI — required for AzureSecretsProvider
    # and the mcp_oauth Key Vault write-back to authenticate in-process.
    azure.app.EnvironmentVarArgs(name="AZURE_CLIENT_ID",     value=args[2]),
    azure.app.EnvironmentVarArgs(name="CLOUD_PLATFORM",      value="azure"),
    *_SEC_ENVS,   # secret-backed env contract (DB_PASSWORD, GEMINI_API_KEY, ...)
])

_DASHBOARD_ENV = _COMMON_ENV.apply(lambda env: [*env, *_DASHBOARD_SEC_ENVS])

# Everything from here down references the ACR images, so it is gated on
# skipCloudRun (deploy.py --action all phase 1 provisions base infra only).
_derived_jobs = cloud_jobs(load_agents(), schedule_utc_offset_hours)
_job_specs = [*_derived_jobs, *SCRIPT_JOBS]

if skip_cloud_run:
    # Keep the outputs present (empty) so deploy.py's pulumi_output() calls
    # resolve instead of erroring between phase 1 and phase 3.
    pulumi.export("jobNames", [])
    pulumi.export("dashboardUrl", "")
else:
    # Dashboard (Container App — long-running)
    dashboard_app = azure.app.ContainerApp("sipp-dashboard",
        resource_group_name=rg.name,
        location=rg.location,
        container_app_name="sipp-dashboard",
        environment_id=cae.id,
        identity=azure.app.ManagedServiceIdentityArgs(
            type=azure.app.ManagedServiceIdentityType.USER_ASSIGNED,
            # Same ARM map form as the Jobs (see _uami_identity_map). The
            # ContainerApps API tolerated the SDK's array form, but the array
            # is still not the documented ARM shape — and anything reading
            # this resource's outputs (the jobs' DASHBOARD_URL env) trips over
            # the mismatch in the Pulumi type layer.
            user_assigned_identities=_uami_identity_map,
        ),
        configuration=azure.app.ConfigurationArgs(
            ingress=azure.app.IngressArgs(
                external=True,
                target_port=5050,
            ),
            registries=[azure.app.RegistryCredentialsArgs(
                server=acr_login_server,
                username=acr_creds.apply(lambda c: c.username or ""),
                password_secret_ref="acr-password",
            )],
            secrets=[
                azure.app.SecretArgs(
                    name="acr-password",
                    value=acr_creds.apply(lambda c: (c.passwords or [{}])[0].get("value", "")),
                ),
                *_KV_SECRET_ARGS,
            ],
        ),
        template=azure.app.TemplateArgs(
            containers=[azure.app.ContainerArgs(
                name="dashboard",
                image=dashboard_img,
                resources=azure.app.ContainerResourcesArgs(cpu=0.5, memory="1Gi"),
                env=_DASHBOARD_ENV,
            )],
            scale=azure.app.ScaleArgs(min_replicas=1, max_replicas=1),
        ),
    )

    # Jobs — DERIVED from config/office-config.json (cloud_run: true) plus the
    # script jobs GCP declares separately (see infra/azure/joblist.py). No
    # `command`: the image ENTRYPOINT is scripts/cloud-entrypoint.sh, which
    # materialises credential files from env and then either runs
    # office_manager.py run $AGENT_MODULE (agent jobs) or execs "$@" (script jobs,
    # which set `args`). A `command=` here would bypass the entrypoint and no
    # credential would ever land (defect 3).

    # Jobs get the dashboard's public URL so infra_check's dashboard probe has
    # a real target (the compose-era `dashboard:5050` DNS name resolves to
    # nothing inside a Container Apps job). The dashboard itself must NOT get
    # this var — it would be a self-referential output cycle.
    _dashboard_fqdn = dashboard_app.configuration.apply(
        lambda c: c.ingress.fqdn if c and c.ingress else ""
    )
    _JOB_BASE_ENV = pulumi.Output.all(_COMMON_ENV, _dashboard_fqdn).apply(
        lambda args: [
            *args[0],
            azure.app.EnvironmentVarArgs(
                name="DASHBOARD_URL",
                value=f"https://{args[1]}" if args[1] else "",
            ),
        ]
    )


    def _job_cron(job: dict) -> str | None:
        """The cron to register for a job.

        Container Apps schedule triggers have no "paused" state — deploy.py halt
        sets sipp:jobsPaused and this emits a never-firing cron (Feb 30 does not
        exist) so no scheduled run can start. Manual jobs are unaffected.
        """
        if not job.get("cron"):
            return None
        return "0 0 30 2 *" if jobs_paused else job["cron"]

    for job in _job_specs:
        if "agent_module" in job:
            # Bind the module in the default arg — a bare closure would capture
            # the LAST loop value when the output resolves (the trap GCP warns
            # about in _SCHEDULES).
            _job_env = _JOB_BASE_ENV.apply(
                lambda env, module=job["agent_module"]: [
                    *env,
                    azure.app.EnvironmentVarArgs(name="AGENT_MODULE", value=module),
                ]
            )
        else:
            _job_env = _JOB_BASE_ENV
        azure.app.Job(f"job-{job['name']}",
            resource_group_name=rg.name,
            location=rg.location,
            job_name=job["name"],
            environment_id=cae.id,
            identity=azure.app.ManagedServiceIdentityArgs(
                type=azure.app.ManagedServiceIdentityType.USER_ASSIGNED,
                # ARM expects a map {id: {}} — the SDK's Sequence form serializes
                # to an array the Jobs API cannot deserialize (live finding
                # 2026-08-12: ContainerApps accepted it, Jobs did not).
                user_assigned_identities=_uami_identity_map,
            ),
            configuration=azure.app.JobConfigurationArgs(
                trigger_type=job.get("trigger", "Schedule"),
                replica_timeout=job["replica_timeout"],
                schedule_trigger_config=(
                    azure.app.JobConfigurationScheduleTriggerConfigArgs(
                        cron_expression=_job_cron(job),
                        parallelism=1,
                        replica_completion_count=1,
                    )
                    if job.get("cron") else None
                ),
                registries=[azure.app.RegistryCredentialsArgs(
                    server=acr_login_server,
                    username=acr_creds.apply(lambda c: c.username or ""),
                    password_secret_ref="acr-password",
                )],
                secrets=[
                    azure.app.SecretArgs(
                        name="acr-password",
                        value=acr_creds.apply(lambda c: (c.passwords or [{}])[0].get("value", "")),
                    ),
                    *_KV_SECRET_ARGS,
                ],
            ),
            template=azure.app.JobTemplateArgs(
                containers=[azure.app.ContainerArgs(
                    name=job["name"],
                    image=jobs_img,
                    args=job.get("args"),
                    resources=azure.app.ContainerResourcesArgs(cpu=1.0, memory="2Gi"),
                    env=_job_env,
                )],
            ),
        )

    # ── DB bootstrap job (manual trigger) ──────────────────────────────────
    # Runs the whole schema/stamp/grant chain INSIDE Azure (no workstation/CI
    # IP allowlisting): CREATE EXTENSION vector per DB, create the sipp_app
    # login role, db_migrate.py upgrade head as sipp_admin, grant + verify,
    # create the sipp_readonly role, then verify_migration_state (the remote
    # schema must match db/schema/*.sql exactly, or the job fails).
    # Started with `az containerapp job start --name sipp-db-bootstrap`.
    _BOOTSTRAP_ENV = _COMMON_ENV.apply(lambda env: [
        *env,
        azure.app.EnvironmentVarArgs(name="DB_DDL_USER", value=db_admin_user),
        azure.app.EnvironmentVarArgs(name="DB_ADMIN_USER", value=db_admin_user),
        azure.app.EnvironmentVarArgs(name="DB_ADMIN_PASSWORD", secret_ref="db-postgres-password"),
        # create_readonly_role.py needs the readonly password to (re)mint
        # sipp_readonly — without this role the dashboard's DB_READONLY_* env
        # is credentials for a login that does not exist.
        azure.app.EnvironmentVarArgs(name="DB_READONLY_PASSWORD", secret_ref="db-readonly-password"),
        azure.app.EnvironmentVarArgs(name="DB_SSLMODE", value="require"),
    ])
    azure.app.Job("job-sipp-db-bootstrap",
        resource_group_name=rg.name,
        location=rg.location,
        job_name="sipp-db-bootstrap",
        environment_id=cae.id,
        identity=azure.app.ManagedServiceIdentityArgs(
            type=azure.app.ManagedServiceIdentityType.USER_ASSIGNED,
            user_assigned_identities=_uami_identity_map,
        ),
        configuration=azure.app.JobConfigurationArgs(
            trigger_type="Manual",
            replica_timeout=1800,
            registries=[azure.app.RegistryCredentialsArgs(
                server=acr_login_server,
                username=acr_creds.apply(lambda c: c.username or ""),
                password_secret_ref="acr-password",
            )],
            secrets=[
                azure.app.SecretArgs(
                    name="acr-password",
                    value=acr_creds.apply(lambda c: (c.passwords or [{}])[0].get("value", "")),
                ),
                *_KV_SECRET_ARGS,
            ],
        ),
        template=azure.app.JobTemplateArgs(
            containers=[azure.app.ContainerArgs(
                name="sipp-db-bootstrap",
                image=jobs_img,
                args=["python3", "scripts/azure-db-bootstrap.py"],
                resources=azure.app.ContainerResourcesArgs(cpu=1.0, memory="2Gi"),
                env=_BOOTSTRAP_ENV,
            )],
        ),
    )

    pulumi.export("jobNames", [*[j["name"] for j in _job_specs], "sipp-db-bootstrap"])
    pulumi.export("dashboardUrl", _dashboard_fqdn)

# ── Outputs (ungated — base infra exists in both phases) ─────────────────────
pulumi.export("resourceGroup",        rg.name)
pulumi.export("acrLoginServer",       acr_login_server)
pulumi.export("storageAccountName",   storage_account.name)
pulumi.export("storageContainerName", blob_container.name)
pulumi.export("keyVaultName",         kv.name)
pulumi.export("postgresHost",         pg_server.fully_qualified_domain_name)
pulumi.export("containerAppsEnv",     cae.name)