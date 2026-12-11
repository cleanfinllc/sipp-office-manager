"""SIPP Office Manager — complete GCP infrastructure via Pulumi."""
from __future__ import annotations

import base64
import json
import re

import pulumi
import pulumi_gcp as gcp

# ── Config ────────────────────────────────────────────────────────────────────
cfg        = pulumi.Config("sipp")
project_id = cfg.require("projectId")
region     = cfg.get("region") or "us-central1"
db_password      = cfg.require_secret("dbPassword")
skip_cloud_run   = cfg.get_bool("skipCloudRun") or False
# Dormancy controls (owner decision 2026-06-12: cloud stack paused until cutover)
jobs_paused      = cfg.get_bool("jobsPaused") or False
dashboard_ingress = cfg.get("dashboardIngress") or "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
# Job-side dashboard probe wiring (F-2). Optional: a stack without a public
# domain or programmatic IAP client simply doesn't get the vars, and the
# infra-check probe falls back to its compose-era targets.
_dashboard_domain = cfg.get("dashboardDomain") or ""
_iap_programmatic_client_id = cfg.get("iapProgrammaticClientId") or ""
# Destroy-proofing (same posture as AWS sipp:rdsDeletionProtection): protected
# unless the stack config explicitly opts out for a sanctioned teardown.
_db_del_prot = cfg.get_bool("dbDeletionProtection")
db_deletion_protection = True if _db_del_prot is None else _db_del_prot
gdrive_folder    = cfg.get("gdriveFolderName") or ""
log_level        = cfg.get("logLevel") or "INFO"
log_retention_days = cfg.get_int("logRetentionDays") or 30
enable_log_alerts  = cfg.get_bool("enableLogAlerts") if cfg.get("enableLogAlerts") is not None else True
enable_log_sink    = cfg.get_bool("enableLogSink") or False

# Derived values
ar_prefix     = f"{region}-docker.pkg.dev/{project_id}/sipp"
# Image references. By default the mutable :latest tag, but `deploy.py` pins the
# freshly-pushed digest (sipp:dashboardImageDigest / sipp:jobsImageDigest) before
# `pulumi up`. Pinning the digest is what makes a code-only rebuild produce a real
# pulumi diff — otherwise the :latest spec never changes and no new Cloud Run
# revision/job is rolled. Falls back to :latest when no digest is configured.
_dash_digest  = cfg.get("dashboardImageDigest")
_jobs_digest  = cfg.get("jobsImageDigest")
dashboard_img = f"{ar_prefix}/dashboard@{_dash_digest}" if _dash_digest else f"{ar_prefix}/dashboard:latest"
jobs_img      = f"{ar_prefix}/jobs@{_jobs_digest}"       if _jobs_digest else f"{ar_prefix}/jobs:latest"
gcs_bucket_name = f"sipp-{project_id}-data"

# ── Artifact Registry ──────────────────────────────────────────────────────────
ar_repo = gcp.artifactregistry.Repository("ar-repo",
    repository_id="sipp",
    format="DOCKER",
    location=region,
    project=project_id,
)

# ── Service Account ────────────────────────────────────────────────────────────
sa = gcp.serviceaccount.Account("sipp-runner",
    account_id="sipp-runner",
    display_name="SIPP Runner",
    project=project_id,
)

for _role in [
    # run.invoker carries run.jobs.run, so it is what lets the dashboard's
    # Launch button trigger plain job executions. It does NOT carry
    # run.jobs.runWithOverrides, so every flagged launch (any dry_run
    # checkbox, ar_checker --months, …) and the om_weekly/om_threads riders
    # (always an AGENT_MODULE override) 403'd — F-9, found 2026-08-17 by the
    # autonomous loop's GUI sweep, masked until then by F-4's earlier 500.
    # Deliberately NOT run.developer: the project's IAM shows that role bound
    # only to DELETED sipp-runner incarnations, i.e. the live SA never held it
    # and plain runs worked anyway — adding it would grant write access to
    # services/jobs the launch path does not need.
    # Pinned by tests/unit/test_gcp_sa_roles.py.
    "roles/run.invoker",
    "roles/run.jobsExecutorWithOverrides",
    "roles/secretmanager.secretAccessor",
    "roles/storage.objectAdmin",
    "roles/cloudsql.client",
    "roles/artifactregistry.reader",
    # sipp-autotest correlates its browser evidence against Cloud Logging from
    # INSIDE the job. Without read access every scenario yellows
    # no_correlation while the dashboard is perfectly healthy — measured on
    # the first in-cloud execution (2026-08-20): 21/21 false findings.
    "roles/logging.viewer",
]:
    _safe = _role.replace("/", "-").replace(".", "-")
    gcp.projects.IAMMember(f"sa-iam-{_safe}",
        project=project_id,
        role=_role,
        member=sa.email.apply(lambda e: f"serviceAccount:{e}"),
    )

# ── Reserved global static IP — the DNS anchor ────────────────────────────────
# Declared at TOP LEVEL, not inside the skip_cloud_run branch: the external
# A-record (managed outside this repo) points here, so this resource must
# survive every compute-only phase. Under skipCloudRun=true a branch-scoped
# declaration made `pulumi up` try to DELETE the imported address — only the
# protect flag stopped it (measured on the 2026-08-14 rebuild). protect=True
# makes deletion a deliberate two-step (unprotect first), never a side effect.
dashboard_ip = gcp.compute.GlobalAddress("sipp-dashboard-ip",
    name="sipp-dashboard-ip",
    project=project_id,
    address_type="EXTERNAL",
    opts=pulumi.ResourceOptions(protect=True),
)
pulumi.export("dashboardIp", dashboard_ip.address)

# ── GCS bucket ─────────────────────────────────────────────────────────────────
bucket = gcp.storage.Bucket("sipp-data",
    name=gcs_bucket_name,
    location=region,
    project=project_id,
    uniform_bucket_level_access=False,
    force_destroy=False,
)

# ── Cloud SQL ──────────────────────────────────────────────────────────────────
sql = gcp.sql.DatabaseInstance("sipp-db",
    name="sipp-db",
    region=region,
    project=project_id,
    database_version="POSTGRES_15",
    settings=gcp.sql.DatabaseInstanceSettingsArgs(
        tier="db-f1-micro",
        disk_autoresize=True,
        ip_configuration=gcp.sql.DatabaseInstanceSettingsIpConfigurationArgs(
            ipv4_enabled=True,
        ),
    ),
    deletion_protection=db_deletion_protection,
)

for _db in ["om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"]:
    gcp.sql.Database(f"db-{_db}",
        name=_db,
        instance=sql.name,
        project=project_id,
    )

gcp.sql.User("sipp-app-user",
    name="sipp_app",
    instance=sql.name,
    password=db_password,
    project=project_id,
)

# ── Secret Manager ──────────────────────────────────────────────────────────────
# Phase-16 era integrations (PowerTrack REST, Tesla Fleet, Enphase v4) — values
# uploaded by deploy.py secrets when present; placeholder "" otherwise (adapters
# treat empty as no-credentials and gracefully skip).
_INTEGRATION_SECRETS = [
    "pt-token",
    "tesla-client-id", "tesla-client-secret", "tesla-refresh-token",
    "enphase-api-key", "enphase-client-id", "enphase-client-secret",
    "enphase-refresh-token",
]

_SECRET_NAMES = [
    *_INTEGRATION_SECRETS,
    "db-password", "gemini-api-key", "google-credentials",
    "token-om", "token-ar", "token-ap", "token-invoicing", "token-cash",
    # Retired 2026-08-17 when Drive moved to domain-wide delegation: no longer
    # uploaded by deploy.py, written by cloud-entrypoint.sh, or injected into
    # any job. The Secret Manager RESOURCE is kept deliberately — dropping the
    # name here makes the next `pulumi up` plan a deletion, which destroys the
    # stored OAuth token and turns a cleanup into a destructive deploy. Removing
    # the resource is a separate, deliberate act with --allow-deletes.
    "gdrive-token",
    "qbo-creds", "plaid-tokens", "plaid-config",
    # Gmail domain-wide-delegation service-account key. Required whenever
    # tenant.json sets gmail_auth="service_account": core/google_delegation.py
    # resolves GMAIL_SA_KEY_FILE -> GOOGLE_APPLICATION_CREDENTIALS ->
    # credentials/sipp-runner-key.json, and NONE of those existed in the jobs.
    # The deployment provisioned five token-* OAuth secrets — the credential
    # shape for the mode this tenant is NOT using — so all four mail checks
    # failed and eight agents with them. Found 2026-08-16 by the autonomous
    # production loop.
    "gmail-sa-key",
    # Rotated Enphase/Tesla OAuth tokens. Both providers rotate the refresh
    # token on EVERY use, and a Cloud Run filesystem does not survive the
    # execution, so the store must live in a secret or the next run replays a
    # consumed token (F-6, 2026-08-16).
    "monitoring-tokens",
    "sunwest-creds", "sunwest-master-pwd",
    "ae-credentials", "incorp-credentials",
    "dashboard-secret-key", "dashboard-api-key",
    "mcp-powertrack-tokens",
    "db-postgres-password",
    "db-readonly-password",
    # EIA v2 retail-sales API key (infra_check's rate probe + fetch_utility_rates).
    # Value uploaded by deploy.py --action secrets from credentials/eia-api-key.json.
    "eia-api-key",
]

# Pulumi creates only the secret CONTAINERS. Real versions come exclusively
# from `deploy.py --action secrets`, which `--action all` runs BEFORE the full
# `pulumi up` that creates Cloud Run revisions — so no revision ever resolves
# version=latest against an empty secret. Placeholder seeding is deliberately
# gone: on 2026-06-12 a Pulumi-published "placeholder" version became `latest`
# and destroyed the real db-postgres-password / db-readonly-password values.
# Secrets an agent rewrites at run time (rotating OAuth tokens). These need
# roles/secretmanager.secretVersionAdder in addition to secretAccessor.
#
# This set is the THIRD leg of a write-back, and the one nobody edits with the
# other two: a provider rotates the token, core/ writes the new version, and the
# SA must be allowed to add it. qbo-creds shipped with the first two only
# (4f16489) and 403'd on every rotation — the run still passes, because
# write-back is deliberately fire-and-forget, so the failure surfaces one run
# later as invalid_grant. Membership is derived and pinned by
# tests/unit/test_rotating_secret_iam.py: anything core/ writes back must be
# listed here.
_ROTATING_SECRETS = {
    "mcp-powertrack-tokens",   # core/mcp_oauth.py, every silent refresh
    "monitoring-tokens",       # core/providers/monitoring/local_overlay.py
    "qbo-creds",               # core/qbo_creds.py — Intuit rotates on refresh
}

secrets: dict[str, gcp.secretmanager.Secret] = {}
for _sname in _SECRET_NAMES:
    _s = gcp.secretmanager.Secret(f"secret-{_sname}",
        secret_id=_sname,
        project=project_id,
        replication=gcp.secretmanager.SecretReplicationArgs(auto={}),
    )
    # Grant SA access to each secret
    gcp.secretmanager.SecretIamMember(f"sa-sec-{_sname}",
        project=project_id,
        secret_id=_s.secret_id,
        role="roles/secretmanager.secretAccessor",
        member=sa.email.apply(lambda e: f"serviceAccount:{e}"),
    )
    # Secrets the RUNTIME rewrites need version-add on top of read. The SA held
    # only secretAccessor, which cannot add a version — so every rotation
    # write-back failed fire-and-forget, including the one mcp_oauth.py has
    # always performed for mcp-powertrack-tokens. Granted per-secret rather
    # than project-wide: only these two are written from inside an agent.
    if _sname in _ROTATING_SECRETS:
        gcp.secretmanager.SecretIamMember(f"sa-secadd-{_sname}",
            project=project_id,
            secret_id=_s.secret_id,
            role="roles/secretmanager.secretVersionAdder",
            member=sa.email.apply(lambda e: f"serviceAccount:{e}"),
        )
    secrets[_sname] = _s

# ── Shared helpers for Cloud Run ───────────────────────────────────────────────

def _sec_env(env_var: str, secret_name: str) -> gcp.cloudrunv2.ServiceTemplateContainerEnvArgs:
    """Return a secret-backed env var for Cloud Run Service."""
    return gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
        name=env_var,
        value_source=gcp.cloudrunv2.ServiceTemplateContainerEnvValueSourceArgs(
            secret_key_ref=gcp.cloudrunv2.ServiceTemplateContainerEnvValueSourceSecretKeyRefArgs(
                secret=secrets[secret_name].secret_id,
                version="latest",
            )
        ),
    )

def _job_sec_env(env_var: str, secret_name: str) -> gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs:
    """Return a secret-backed env var for Cloud Run Job."""
    return gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
        name=env_var,
        value_source=gcp.cloudrunv2.JobTemplateTemplateContainerEnvValueSourceArgs(
            secret_key_ref=gcp.cloudrunv2.JobTemplateTemplateContainerEnvValueSourceSecretKeyRefArgs(
                secret=secrets[secret_name].secret_id,
                version="latest",
            )
        ),
    )

_sql_volume = gcp.cloudrunv2.ServiceTemplateVolumeArgs(
    name="cloudsql",
    cloud_sql_instance=gcp.cloudrunv2.ServiceTemplateVolumeCloudSqlInstanceArgs(
        instances=[sql.connection_name],
    ),
)
_sql_mount = gcp.cloudrunv2.ServiceTemplateContainerVolumeMountArgs(
    name="cloudsql", mount_path="/cloudsql",
)

_job_sql_volume = gcp.cloudrunv2.JobTemplateTemplateVolumeArgs(
    name="cloudsql",
    cloud_sql_instance=gcp.cloudrunv2.JobTemplateTemplateVolumeCloudSqlInstanceArgs(
        instances=[sql.connection_name],
    ),
)
_job_sql_mount = gcp.cloudrunv2.JobTemplateTemplateContainerVolumeMountArgs(
    name="cloudsql", mount_path="/cloudsql",
)

_db_host_env = sql.connection_name.apply(lambda cn: f"/cloudsql/{cn}")

_integration_job_secrets = [
    ("PT_TOKEN",              "pt-token"),
    ("TESLA_CLIENT_ID",       "tesla-client-id"),
    ("TESLA_CLIENT_SECRET",   "tesla-client-secret"),
    ("TESLA_REFRESH_TOKEN",   "tesla-refresh-token"),
    ("ENPHASE_API_KEY",       "enphase-api-key"),
    ("ENPHASE_CLIENT_ID",     "enphase-client-id"),
    ("ENPHASE_CLIENT_SECRET", "enphase-client-secret"),
    ("ENPHASE_REFRESH_TOKEN", "enphase-refresh-token"),
    ("SECRET_EIA_API_KEY",    "eia-api-key"),
]

_common_job_secrets = [
    *_integration_job_secrets,
    ("SECRET_GMAIL_SA_KEY",       "gmail-sa-key"),
    ("SECRET_MONITORING_TOKENS",  "monitoring-tokens"),
    ("DB_PASSWORD",               "db-password"),
    ("GEMINI_API_KEY",            "gemini-api-key"),
    ("GOOGLE_CREDENTIALS_JSON",   "google-credentials"),
    ("SECRET_GMAIL_TOKEN_OM",     "token-om"),
    ("SECRET_GMAIL_TOKEN_AP",     "token-ap"),
    ("SECRET_GMAIL_TOKEN_AR",     "token-ar"),
    ("SECRET_GMAIL_TOKEN_INVOICING", "token-invoicing"),
    ("SECRET_GMAIL_TOKEN_CASH",   "token-cash"),
    ("SECRET_QBO_CREDS",          "qbo-creds"),
    ("SECRET_PLAID_TOKENS",       "plaid-tokens"),
    ("SECRET_PLAID_CONFIG",       "plaid-config"),
    ("SECRET_SUNWEST_CREDS",      "sunwest-creds"),
    ("SUNWEST_MASTER_PWD",        "sunwest-master-pwd"),
    ("AE_CREDENTIALS",            "ae-credentials"),
    ("INCORP_CREDS",              "incorp-credentials"),
    ("SECRET_MCP_POWERTRACK_TOKENS", "mcp-powertrack-tokens"),
]

# ── Cloud Run Service (dashboard) ──────────────────────────────────────────────
if not skip_cloud_run:
    dashboard = gcp.cloudrunv2.Service("sipp-dashboard",
        name="sipp-dashboard",
        location=region,
        project=project_id,
        ingress=dashboard_ingress,
        template=gcp.cloudrunv2.ServiceTemplateArgs(
            service_account=sa.email,
            scaling=gcp.cloudrunv2.ServiceTemplateScalingArgs(
                min_instance_count=0,
                max_instance_count=2,
            ),
            volumes=[_sql_volume],
            containers=[
                gcp.cloudrunv2.ServiceTemplateContainerArgs(
                    image=dashboard_img,
                    ports=gcp.cloudrunv2.ServiceTemplateContainerPortsArgs(container_port=5050),
                    resources=gcp.cloudrunv2.ServiceTemplateContainerResourcesArgs(
                        # 1Gi, not 512Mi: /api/chat (Gemini orchestrator +
                        # LangGraph) OOMed the 512Mi container and Cloud Run
                        # answered 503 (measured 2026-08-14, cloud suite).
                        limits={"cpu": "1", "memory": "1Gi"},
                        cpu_idle=True,
                        startup_cpu_boost=True,
                    ),
                    volume_mounts=[_sql_mount],
                    envs=[
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="LOG_FORMAT",      value="json"),
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="LOG_LEVEL",       value=log_level),
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="PROJECT_ID",      value=project_id),
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="DB_PORT",         value="5432"),
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="DB_USER",         value="sipp_app"),
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="DASHBOARD_HTTPS", value="1"),
                        # The config bucket, as on every job. Without it the
                        # dashboard neither restores run-time config edits at
                        # start (cloud-entrypoint.sh) nor can persist them
                        # (core/durable_config) — vendor-map saves were lost on
                        # every restart.
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GCS_BUCKET", value=gcs_bucket_name),
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="DB_HOST",
                            value=_db_host_env),
                        # DERIVED from the job list, never re-listed by hand.
                        # The dashboard runs agent sub-actions as SUBPROCESSES
                        # of its own container (AP Tools -> AP Invoices runs
                        # step4_file.py in-process, not as a Cloud Run job), so
                        # it needs the same credentials the jobs get. This block
                        # used to be a hand-written subset and had drifted by
                        # SEVEN secrets: SECRET_GMAIL_SA_KEY, SECRET_QBO_CREDS,
                        # SECRET_PLAID_CONFIG, SECRET_PLAID_TOKENS,
                        # SECRET_SUNWEST_CREDS, SECRET_MONITORING_TOKENS and
                        # SECRET_EIA_API_KEY were injected into every job and
                        # into no service. cloud-entrypoint.sh writes
                        # credentials/sipp-runner-key.json only when
                        # SECRET_GMAIL_SA_KEY is set, so AP Tools died with
                        # "no service-account key found" while the identical
                        # agent succeeded as a scheduled job.
                        *[_sec_env(_e, _s) for _e, _s in _common_job_secrets],
                        # Service-only: the dashboard's own session/auth keys and
                        # the DB roles the jobs have no use for.
                        _sec_env("DASHBOARD_SECRET_KEY",    "dashboard-secret-key"),
                        _sec_env("DASHBOARD_API_KEY",       "dashboard-api-key"),
                        # Read-only DB role for MCP DB server
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
                            name="DB_READONLY_USER", value="sipp_readonly"),
                        _sec_env("DB_READONLY_PASSWORD", "db-readonly-password"),
                        # DDL role for the cold-start self-migrate
                        # (cloud-entrypoint.sh). Without this, migrations run
                        # as sipp_app, which does not own the tables — owner
                        # DDL fails and rolls back silently. Matches the
                        # Azure/AWS bootstrap wiring.
                        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
                            name="DB_DDL_USER", value="postgres"),
                        _sec_env("DB_DDL_PASSWORD", "db-postgres-password"),
                    ],
                )
            ],
        ),
        opts=pulumi.ResourceOptions(depends_on=[sa, sql, *secrets.values()]),
    )
    pulumi.export("dashboardUrl", dashboard.uri)

    # ── External HTTPS Load Balancer + IAP (public entry point) ────────────────
    # Fronts the internal-ingress Cloud Run service at https://<domain> behind
    # Identity-Aware Proxy. Wired to the pre-existing reserved static IP so the
    # DNS A-record (managed outside this project) keeps resolving unchanged.
    # Per-deployment identity — set in Pulumi.<stack>.yaml (sipp:dashboardDomain),
    # never hardcoded here. require() fails fast rather than defaulting to
    # another tenant's domain.
    lb_domain = cfg.require("dashboardDomain")

    # (The reserved static IP is declared at top level — see above.)

    # Serverless NEG → Cloud Run service (binds by name).
    dashboard_neg = gcp.compute.RegionNetworkEndpointGroup("sipp-dashboard-neg",
        name="sipp-dashboard-neg",
        project=project_id,
        region=region,
        network_endpoint_type="SERVERLESS",
        cloud_run=gcp.compute.RegionNetworkEndpointGroupCloudRunArgs(
            service=dashboard.name,
        ),
    )

    # Backend service with IAP enabled (IAP-managed OAuth — no custom client).
    dashboard_backend = gcp.compute.BackendService("sipp-dashboard-backend",
        name="sipp-dashboard-backend",
        project=project_id,
        protocol="HTTPS",
        timeout_sec=30,
        load_balancing_scheme="EXTERNAL_MANAGED",
        connection_draining_timeout_sec=0,
        backends=[gcp.compute.BackendServiceBackendArgs(group=dashboard_neg.id)],
        iap=gcp.compute.BackendServiceIapArgs(enabled=True),
    )

    # Whoever runs `pulumi up` must be able to read and set the IAP policy:
    # every WebBackendServiceIamMember below does a read-modify-write of it, and
    # the Editor role does NOT include iap.webServices.getIamPolicy. sipp-deployer
    # lacked it, so the first `iapMembers` entry failed the whole update with a
    # 403 (2026-12-11). The deploying identity already holds
    # projectIamAdmin (scripts/gcp-setup.py DEPLOYER_ROLES), so it grants itself
    # the role here and nobody has to remember a manual step. retain_on_delete:
    # a later run by a DIFFERENT identity must not revoke this one's grant.
    # Pinned by tests/unit/test_iap_members_config.py.
    _caller = gcp.organizations.get_client_open_id_user_info().email
    _caller_member = (
        f"serviceAccount:{_caller}" if _caller.endswith(".gserviceaccount.com")
        else f"user:{_caller}"
    )
    _iap_admin_grant = gcp.projects.IAMMember(
        "deployer-iap-admin-" + re.sub(r"[^a-z0-9]+", "-", _caller.lower()).strip("-"),
        project=project_id,
        role="roles/iap.admin",
        member=_caller_member,
        opts=pulumi.ResourceOptions(retain_on_delete=True),
    )
    _iap_opts = pulumi.ResourceOptions(depends_on=[_iap_admin_grant])

    # Who may pass IAP. Mirrors the live allow-list.
    gcp.iap.WebBackendServiceIamMember("iap-access-admin",
        project=project_id,
        web_backend_service=dashboard_backend.name,
        role="roles/iap.httpsResourceAccessor",
        member=f"user:{cfg.require('adminEmail')}",
        opts=_iap_opts,
    )

    # Further people who may pass IAP: stack config `sipp:iapMembers`, a list of
    # emails ("user:" assumed) or full IAM members ("group:ops@…"). Passing IAP
    # is not access to the app: a first sign-in lands as an inactive dashboard
    # user with no roles until an admin approves it (core/auth.py).
    # The admin keeps its own resource above — renaming it would make Pulumi
    # delete the old binding, which can revoke the admin's access mid-update.
    # Each member's resource name is derived from the member, so reordering
    # the list changes nothing and removing one deletes only that grant.
    _admin_member = f"user:{cfg.require('adminEmail')}".lower()
    _seen_iap = {_admin_member}
    for _raw in cfg.get_object("iapMembers") or []:
        _m = str(_raw).strip()
        if not _m:
            continue
        if ":" not in _m:
            _m = f"user:{_m}"
        _m = _m.lower()
        if _m in _seen_iap:
            continue
        _seen_iap.add(_m)
        _slug = re.sub(r"[^a-z0-9]+", "-", _m).strip("-")
        gcp.iap.WebBackendServiceIamMember(f"iap-access-{_slug}",
            project=project_id,
            web_backend_service=dashboard_backend.name,
            role="roles/iap.httpsResourceAccessor",
            member=_m,
            opts=_iap_opts,
        )

    # The runner SA also passes IAP so `deploy.py --action verify` can probe
    # /health through the public LB with an impersonated ID token — the only
    # path that proves what a browser actually reaches.
    gcp.iap.WebBackendServiceIamMember("iap-access-runner",
        project=project_id,
        web_backend_service=dashboard_backend.name,
        role="roles/iap.httpsResourceAccessor",
        member=sa.email.apply(lambda e: f"serviceAccount:{e}"),
        opts=_iap_opts,
    )

    # IAP fronts an INTERNAL-ingress Cloud Run service, so after IAP admits a
    # request its own service agent must be able to invoke the service. Without
    # this every admitted request — browser included — dies with Cloud Run's
    # 403 (measured on the 2026-08-14 rebuild; the old deployment carried this
    # grant by hand, which is how it survived undocumented).
    _project_number = gcp.organizations.get_project(project_id=project_id).number
    gcp.cloudrunv2.ServiceIamMember("iap-agent-invoker",
        project=project_id,
        location=region,
        name=dashboard.name,
        role="roles/run.invoker",
        member=f"serviceAccount:service-{_project_number}@gcp-sa-iap.iam.gserviceaccount.com",
    )

    # Google-managed SSL certificate for the domain.
    dashboard_cert = gcp.compute.ManagedSslCertificate("sipp-dashboard-cert",
        name="sipp-dashboard-cert",
        project=project_id,
        managed=gcp.compute.ManagedSslCertificateManagedArgs(domains=[lb_domain]),
    )

    dashboard_urlmap = gcp.compute.URLMap("sipp-dashboard-url-map",
        name="sipp-dashboard-url-map",
        project=project_id,
        default_service=dashboard_backend.id,
    )

    dashboard_proxy = gcp.compute.TargetHttpsProxy("sipp-dashboard-https-proxy",
        name="sipp-dashboard-https-proxy",
        project=project_id,
        url_map=dashboard_urlmap.id,
        ssl_certificates=[dashboard_cert.id],
    )

    gcp.compute.GlobalForwardingRule("sipp-dashboard-fwd-rule",
        name="sipp-dashboard-fwd-rule",
        project=project_id,
        target=dashboard_proxy.id,
        ip_address=dashboard_ip.address,
        port_range="443",
        load_balancing_scheme="EXTERNAL",
    )

    pulumi.export("dashboardDomain", lb_domain)

# ── Cloud Run Jobs ──────────────────────────────────────────────────────────────
# The job SET is derived from config/office-config.json via gcp_joblist (one
# job per cloud_run:true agent, om_threads/om_weekly riding sipp-om-manager)
# — the same standing guard as the AWS/Azure legs. Only per-job RESOURCE
# tuning lives here, keyed by job name; anything unlisted gets the default.
import gcp_joblist  # noqa: E402  (repo root added to sys.path inside)
from core.proc import (  # noqa: E402
    AGENT_TIMEOUT_ENV, TRIGGER_ENV, agent_timeout_for_job)

# job_name → (memory, cpu, timeout_sec, extra_envs)
_JOB_RESOURCES = {
    # No GDRIVE_OAUTH_TOKEN_FILE: Drive moved to the service account
    # (domain-wide delegation) on 2026-08-17, so credentials/gdrive-token.json
    # is neither uploaded by deploy.py nor written by cloud-entrypoint.sh. The
    # env var survived the migration pointing at a file that no longer exists
    # — dead config that reads as working wiring, which is why
    # tests/unit/test_entrypoint_provisions_canonical_paths.py now fails on it.
    "sipp-om-manager":      ("1Gi",   "1", 3600, {}),
    "sipp-ap-checker":      ("512Mi", "1", 1800, {}),
    "sipp-entity-calendar": ("1Gi",   "1", 3600, {}),
    "sipp-infra-check":     ("1Gi",   "1", 1800, {}),
    "sipp-lender-packager": ("1Gi",   "1", 3600, {}),
    "sipp-market-feed":     ("512Mi", "1", 900,  {}),
    # OCR renders every page it cannot read natively to a 150dpi image
    # (PyMuPDF for the Gemini vision fallback, poppler for Tesseract) and holds
    # the whole PDF in memory around a Drive download/re-upload, so the 512Mi
    # default is thin for a staging folder of scanned statements. The run is
    # serial over the folder — one Gemini call per unrecognised document — so
    # the timeout scales with folder size, not document size.
    "sipp-file-renamer":    ("1Gi",   "1", 3600, {}),
    # Headless Chromium (SunWest balance scrape: login, emailed code, six
    # account switches) beside Python — the 512Mi default is not enough for a
    # renderer. The run waits up to 2 min for the login code by mail.
    "sipp-cash-management": ("2Gi",   "1", 1800, {}),
}
_JOB_RESOURCE_DEFAULT = ("512Mi", "1", 1800, {})

# Per-job Cloud Run task retries. DEFAULT 0.
#
# A retry is right only when a failure is plausibly transient AND the job is
# idempotent. Most of these agents write mail drafts, Drive files or DB rows, so
# a blind retry duplicates them (CLAUDE.md, *Fetch on demand*: two runs over one
# message leave two PDFs). Measured 2026-10-13: sipp-ap-checker at
# max_retries=1 re-ran its whole task after a deterministic FileNotFoundError
# (runs #1895 -> #1896), wrote a second `failure` run, and the fetch-mail status
# poller — which correlates on the FIRST run id — never showed the operator the
# retry.
#
# Leave a job at 0 unless you can point at idempotency (an upsert, no mail, no
# Drive create). Anything nonzero MUST carry a reason on the same line; the
# parity test (tests/unit/test_gcp_job_retries.py) enforces that.
_JOB_RETRIES: dict[str, int] = {}
_JOB_RETRIES_DEFAULT = 0

# A job is one short-lived process: two connections per database is plenty,
# and the default five let a handful of concurrent jobs exhaust the 25-slot
# Cloud SQL instance (2026-11-10). The dashboard service keeps the default.
JOB_DB_POOL_MAX = "2"


def _job_pool_env():
    return gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
        name="DB_POOL_MAX", value=JOB_DB_POOL_MAX)


_agents = gcp_joblist.load_agents()
_JOBS = [
    (j["name"], j["agent_module"], *_JOB_RESOURCES.get(j["name"], _JOB_RESOURCE_DEFAULT))
    for j in gcp_joblist.cloud_jobs(_agents)
]

if not skip_cloud_run:
    for _jname, _module, _mem, _cpu, _timeout, _extra in _JOBS:
        _safe = _jname.replace("-", "_")
        _envs = [
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="LOG_FORMAT", value="json"),
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="LOG_LEVEL", value=log_level),
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="AGENT_MODULE", value=_module),
            # The agent must finish (and record itself) BEFORE Cloud Run kills the
            # task: SIPP_AGENT_TIMEOUT = this job's timeout minus a margin,
            # derived by core.proc so the two cannot drift
            # (tests/unit/test_agent_timeout_margin.py). Without it BaseAgent
            # waited a fixed 3600s, so a 1800s job was killed first and its
            # run row stayed 'running'.
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name=AGENT_TIMEOUT_ENV, value=str(agent_timeout_for_job(_timeout))),
            # runs.triggered_by: a dashboard launch overrides this per execution.
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name=TRIGGER_ENV, value="cloud_scheduler"),
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="GCS_BUCKET", value=gcs_bucket_name),
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="PROJECT_ID", value=project_id),
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="DB_PORT", value="5432"),
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="DB_USER", value="sipp_app"),
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="DB_HOST", value=_db_host_env),
            _job_pool_env(),
            gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                name="GDRIVE_BASE_FOLDER", value=gdrive_folder),
            # Dashboard health probe through IAP (F-2, decided 2026-08-16).
            # AWS (__main__.py:564) and Azure (:428) have set DASHBOARD_URL on
            # every job since W10/W12; GCP never did, so infra_check's CRITICAL
            # dashboard check probed two compose-era addresses and was
            # permanently RED in production. The IAP client id rides along so
            # the probe can mint an identity token via the metadata server —
            # an unauthenticated probe only harvests IAP's login redirect.
            *([gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                   name="DASHBOARD_URL", value=f"https://{_dashboard_domain}"),
               gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                   name="IAP_CLIENT_ID", value=_iap_programmatic_client_id)]
              if _dashboard_domain and _iap_programmatic_client_id else []),
            *[_job_sec_env(env_var, sname) for env_var, sname in _common_job_secrets],
            *[gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(name=k, value=v)
              for k, v in _extra.items()],
        ]
        gcp.cloudrunv2.Job(f"job-{_safe}",
            name=_jname,
            location=region,
            project=project_id,
            template=gcp.cloudrunv2.JobTemplateArgs(
                template=gcp.cloudrunv2.JobTemplateTemplateArgs(
                    service_account=sa.email,
                    timeout=f"{_timeout}s",
                    max_retries=_JOB_RETRIES.get(_jname, _JOB_RETRIES_DEFAULT),
                    volumes=[_job_sql_volume],
                    containers=[
                        gcp.cloudrunv2.JobTemplateTemplateContainerArgs(
                            image=jobs_img,
                            resources=gcp.cloudrunv2.JobTemplateTemplateContainerResourcesArgs(
                                limits={"cpu": _cpu, "memory": _mem},
                            ),
                            volume_mounts=[_job_sql_mount],
                            envs=_envs,
                        )
                    ],
                )
            ),
            opts=pulumi.ResourceOptions(depends_on=[sa, sql, *secrets.values()]),
        )

    # Script jobs (run a script directly, no AGENT_MODULE) — the list lives in
    # gcp_joblist.SCRIPT_JOBS, single source for the program and the parity
    # test. NOTE: the warehouse job is named sipp-warehouse-rebuild because the
    # original "sipp-warehouse" name is tombstoned by a 2026-06-12 delete
    # (Cloud Run 409s creates on recently deleted names while describe 404s).
    _script_envs = [
        gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
            name="LOG_FORMAT", value="json"),
        gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
            name="LOG_LEVEL", value=log_level),
        gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
            name="GCS_BUCKET", value=gcs_bucket_name),
        gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
            name="PROJECT_ID", value=project_id),
        gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
            name="DB_PORT", value="5432"),
        gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
            name="DB_USER", value="sipp_app"),
        gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
            name="DB_HOST", value=_db_host_env),
        _job_pool_env(),
        *[_job_sec_env(env_var, sname) for env_var, sname in _common_job_secrets],
    ]
    for _sjname, _sjargs, _sjmem, _sjtimeout, _sjcron in gcp_joblist.SCRIPT_JOBS:
        _sj_envs = _script_envs
        _sj_cpu = "1"
        if _sjname == "sipp-autotest":
            # The report-only autonomous test agent probes production through
            # the PUBLIC IAP route — the same path a browser takes — so it
            # needs the dashboard URL, the IAP programmatic audience (the job
            # runs as the runner SA, which is already on the IAP allow-list),
            # and GEMINI_API_KEY from the common job secrets. 2 CPU for headless Chromium beside the
            # decision engine.
            _sj_cpu = "2"
            _sj_envs = [
                *_script_envs,
                gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                    name="DEPLOY_PROFILE", value="cloud"),
                gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                    name="DASHBOARD_URL",
                    value=f"https://{_dashboard_domain}" if _dashboard_domain else ""),
                gcp.cloudrunv2.JobTemplateTemplateContainerEnvArgs(
                    name="IAP_CLIENT_ID", value=_iap_programmatic_client_id),
            ]
        gcp.cloudrunv2.Job(f"job-{_sjname.replace('-', '_')}",
            name=_sjname,
            location=region,
            project=project_id,
            template=gcp.cloudrunv2.JobTemplateArgs(
                template=gcp.cloudrunv2.JobTemplateTemplateArgs(
                    service_account=sa.email,
                    timeout=f"{_sjtimeout}s",
                    max_retries=_JOB_RETRIES.get(_sjname, _JOB_RETRIES_DEFAULT),
                    volumes=[_job_sql_volume],
                    containers=[
                        gcp.cloudrunv2.JobTemplateTemplateContainerArgs(
                            image=jobs_img,
                            args=_sjargs,
                            resources=gcp.cloudrunv2.JobTemplateTemplateContainerResourcesArgs(
                                limits={"cpu": _sj_cpu, "memory": _sjmem},
                            ),
                            volume_mounts=[_job_sql_mount],
                            envs=_sj_envs,
                        )
                    ],
                )
            ),
            opts=pulumi.ResourceOptions(depends_on=[sa, sql, *secrets.values()]),
        )

# ── Cloud Scheduler ────────────────────────────────────────────────────────────
# Triggers are DERIVED from office-config schedule objects (gcp_joblist),
# evaluated in America/Los_Angeles — no UTC shift, unlike the AWS/Azure legs.
# The old literal table had drifted from config: sipp-ppa-invoicing fired at
# 09:00 while office-config and the local scheduler said 08:00.
# (cron, scheduler-job-name, cloud-run-job-name, optional AGENT_MODULE override)
_SCHEDULES = [
    (s["cron"], s["name"], s["job"], s["agent_module"])
    for s in (gcp_joblist.cloud_schedules(_agents) + gcp_joblist.script_schedules())
]

if not skip_cloud_run:
    for _cron, _sname, _jname, _module_override in _SCHEDULES:
        _safe_sname = _sname.replace("-", "_")
        # region and project_id are plain strings from pulumi.Config — no Output needed.
        # Using Output.all + lambda here causes closure capture: all URIs would
        # point to the last _jname. Build the URI directly as a plain string.
        _uri = (
            f"https://{region}-run.googleapis.com"
            f"/apis/run.googleapis.com/v1"
            f"/namespaces/{project_id}/jobs/{_jname}:run"
        )
        _body = None
        if _module_override:
            _body_str = json.dumps({
                "overrides": {
                    "containerOverrides": [{
                        "env": [{"name": "AGENT_MODULE", "value": _module_override}]
                    }]
                }
            })
            _body = base64.b64encode(_body_str.encode()).decode()

        _http_target = gcp.cloudscheduler.JobHttpTargetArgs(
            http_method="POST",
            uri=_uri,
            body=_body,
            oauth_token=gcp.cloudscheduler.JobHttpTargetOauthTokenArgs(
                service_account_email=sa.email,
            ),
        )
        gcp.cloudscheduler.Job(f"sched-{_safe_sname}",
            name=_sname,
            region=region,
            project=project_id,
            schedule=_cron,
            time_zone="America/Los_Angeles",
            paused=jobs_paused,
            http_target=_http_target,
            opts=pulumi.ResourceOptions(depends_on=[sa]),
        )

# ── Cloud Logging — log-based metric + alert policy ───────────────────────────
# Counts ERROR / CRITICAL log entries emitted by all Cloud Run resources.
# Enabling this creates an alerting policy so ops gets notified within 5 min.

error_log_metric = gcp.logging.Metric("sipp-error-log-metric",
    name="sipp/error_log_count",
    filter=(
        'resource.type="cloud_run_revision" '
        f'labels."run.googleapis.com/project"="{project_id}" '
        "severity>=ERROR"
    ),
    metric_descriptor=gcp.logging.MetricMetricDescriptorArgs(
        metric_kind="DELTA",
        value_type="INT64",
        display_name="SIPP Error Log Count",
    ),
    project=project_id,
)

if enable_log_alerts:
    gcp.monitoring.AlertPolicy("sipp-critical-log-alert",
        display_name="SIPP — CRITICAL log entries detected",
        combiner="OR",
        conditions=[gcp.monitoring.AlertPolicyConditionArgs(
            display_name="critical-logs-threshold",
            condition_threshold=gcp.monitoring.AlertPolicyConditionConditionThresholdArgs(
                filter=pulumi.Output.concat(
                    'metric.type="logging.googleapis.com/user/',
                    error_log_metric.name,
                    '" resource.type="cloud_run_revision"',
                ),
                comparison="COMPARISON_GT",
                threshold_value=0,
                duration="300s",
                aggregations=[gcp.monitoring.AlertPolicyConditionConditionThresholdAggregationArgs(
                    alignment_period="300s",
                    per_series_aligner="ALIGN_COUNT",
                )],
            ),
        )],
        notification_channels=[],
        alert_strategy=gcp.monitoring.AlertPolicyAlertStrategyArgs(
            auto_close="604800s",
        ),
        project=project_id,
        opts=pulumi.ResourceOptions(depends_on=[error_log_metric]),
    )

# ── Log sink — optional GCS archival (set sipp:enableLogSink=true per stack) ──
if enable_log_sink:
    log_archive = gcp.storage.Bucket("sipp-log-archive",
        name=f"sipp-{project_id}-logs",
        location=region,
        project=project_id,
        force_destroy=False,
        lifecycle_rules=[gcp.storage.BucketLifecycleRuleArgs(
            action=gcp.storage.BucketLifecycleRuleActionArgs(type="Delete"),
            condition=gcp.storage.BucketLifecycleRuleConditionArgs(age=log_retention_days),
        )],
    )

    log_sink = gcp.logging.ProjectSink("sipp-log-sink",
        name="sipp-log-sink",
        destination=log_archive.name.apply(lambda n: f"storage.googleapis.com/{n}"),
        filter=(
            'resource.type="cloud_run_revision" '
            f'labels."run.googleapis.com/project"="{project_id}"'
        ),
        unique_writer_identity=True,
        project=project_id,
    )

    # Grant the sink's writer identity write access to the archive bucket.
    gcp.storage.BucketIAMMember("sipp-log-sink-writer",
        bucket=log_archive.name,
        role="roles/storage.objectCreator",
        member=log_sink.writer_identity,
    )

    pulumi.export("logArchiveBucket", log_archive.name)

pulumi.export("errorLogMetric", error_log_metric.name)

# ── Stack outputs (consumed by deploy.py) ─────────────────────────────────────
pulumi.export("projectId",  project_id)
pulumi.export("region",     region)
pulumi.export("gcsBucket",  bucket.name)
pulumi.export("saEmail",    sa.email)
pulumi.export("sqlConnName",sql.connection_name)
pulumi.export("arRepo",     ar_repo.name)