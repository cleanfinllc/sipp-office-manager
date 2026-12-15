"""SIPP Office Manager — AWS infrastructure via Pulumi (W12 parity).

Brings the AWS leg to the same bar Azure reached in W10: a live
``deploy.py --cloud aws --action all`` through /health 200, the db-bootstrap
task Succeeded with schema verified, all ~26 EventBridge schedules provisioned,
and a second ``pulumi up`` that does NOT destroy the uploaded secrets.

Structure mirrors infra/azure/__main__.py:

  * config surface read up front (tenantId, skipCloudRun, jobsPaused,
    seedSecretPlaceholders, digest pins, dbAdminUser, scheduleUtcOffsetHours,
    networkingMode, RDS sizing/protection)
  * substrate (PR 1): VPC + public/private subnets + NAT, security groups
    scoped to the ALB, TWO ECR repos (dashboard + jobs — the single-repo
    shape made both deploy.py pushes fail: ECR has no push-time auto-create),
    five RDS databases with the sipp_admin/sipp_app role split, S3,
    29 Secrets Manager secrets with gated + ignore_changes seeding,
    execution/task IAM roles split, CloudWatch log group + alarm
  * compute (PR 3): Fargate task definitions (dashboard/jobs/bootstrap),
    ALB + target group with /health, ECS service, EventBridge Scheduler
    schedules (6-field cron, 1=Sunday) driving RunTask, all gated by
    skipCloudRun so `--action all` phase 1 can provision base infra before
    any image exists.

Cron dialect verified against
https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html
on 2026-08-13: 6 fields, day-of-week 1=Sunday..7=Saturday, year required,
`?` in one of day-of-month/day-of-week.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pulumi
import pulumi_aws as aws

# Same-dir SDK-free helpers (names.py) and the repo root (infra/aws/joblist.py)
# must be importable when Pulumi runs this file directly.
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from aws_joblist import SCRIPT_JOBS, cloud_jobs, load_agents
from aws_names import aws_name, ecr_repo_name

# ── Config ────────────────────────────────────────────────────────────────────
cfg          = pulumi.Config("sipp")
tenant_id    = cfg.get("tenantId") or "sipp"
region       = cfg.get("region") or "us-east-1"
db_password  = cfg.require_secret("dbPassword")

log_level           = cfg.get("logLevel") or "INFO"
log_retention_days  = cfg.get_int("logRetentionDays") or 30
enable_log_alerts   = cfg.get_bool("enableLogAlerts") if cfg.get("enableLogAlerts") is not None else True
alert_sns_arn       = cfg.get("alertSnsArn") or ""

# Read up front so the config surface is explicit in one place; consumed by
# PR 3 (compute), PR 4 (bootstrap) and PR 5 (deploy.py).
jobs_paused = cfg.get_bool("jobsPaused") or False
seed_secret_placeholders = cfg.get_bool("seedSecretPlaceholders")
if seed_secret_placeholders is None:
    seed_secret_placeholders = True
dashboard_image_digest = cfg.get("dashboardImageDigest")
jobs_image_digest      = cfg.get("jobsImageDigest")
db_admin_user          = cfg.get("dbAdminUser") or "sipp_admin"
schedule_utc_offset_hours = cfg.get_int("scheduleUtcOffsetHours")
if schedule_utc_offset_hours is None:
    schedule_utc_offset_hours = 8
# deploy.py --action all phase 1 sets sipp:skipCloudRun=true so the base infra
# (VPC, ECR, RDS, S3, secrets, IAM, cluster) is provisioned BEFORE any image
# exists — ECS validates image accessibility at task creation. Mirrors the
# Azure and GCP programs.
skip_cloud_run = cfg.get_bool("skipCloudRun") or False

# Networking + RDS owner-decision surface (W12 handover final section):
#   sipp:networkingMode          "nat" (default) | "endpoints"
#   sipp:rdsInstanceClass        default db.t3.micro
#   sipp:rdsEngineVersion        default 15.18 (pgvector needs >= 15.2;
#                                15.5 was the old default but is NOT available
#                                in every region — verified live 2026-08-14)
#   sipp:rdsDeletionProtection   default false
#   sipp:rdsBackupRetentionDays  default 7
#   sipp:rdsSkipFinalSnapshot    default false (protect data on destroy)
networking_mode         = cfg.get("networkingMode") or "nat"
rds_instance_class      = cfg.get("rdsInstanceClass") or "db.t3.micro"
rds_engine_version      = cfg.get("rdsEngineVersion") or "15.18"
rds_deletion_protection = cfg.get_bool("rdsDeletionProtection") or False
rds_backup_retention_days = cfg.get_int("rdsBackupRetentionDays") or 7
rds_skip_final_snapshot = cfg.get_bool("rdsSkipFinalSnapshot") or False


# ── VPC + Networking (PR 1, defect 8) ─────────────────────────────────────────
vpc = aws.ec2.Vpc("sipp-vpc",
    cidr_block="10.0.0.0/16",
    enable_dns_support=True,
    enable_dns_hostnames=True,
    tags={"Name": f"sipp-{tenant_id}-vpc"},
)

# 2 public (ALB + NAT) + 2 private (Fargate tasks + RDS) subnets across a/b.
public_subnets, private_subnets = [], []
for i, az_suffix in enumerate(["a", "b"]):
    public_subnets.append(aws.ec2.Subnet(f"sipp-pub-{i}",
        vpc_id=vpc.id,
        cidr_block=f"10.0.{i}.0/24",
        availability_zone=f"{region}{az_suffix}",
        map_public_ip_on_launch=False,
        tags={"Name": f"sipp-{tenant_id}-pub-{i}"},
    ))
    private_subnets.append(aws.ec2.Subnet(f"sipp-priv-{i}",
        vpc_id=vpc.id,
        cidr_block=f"10.0.{i + 2}.0/24",
        availability_zone=f"{region}{az_suffix}",
        tags={"Name": f"sipp-{tenant_id}-priv-{i}"},
    ))

igw = aws.ec2.InternetGateway("sipp-igw",
    vpc_id=vpc.id,
    tags={"Name": f"sipp-{tenant_id}-igw"},
)

public_rt = aws.ec2.RouteTable("sipp-public-rt",
    vpc_id=vpc.id,
    routes=[aws.ec2.RouteTableRouteArgs(
        cidr_block="0.0.0.0/0",
        gateway_id=igw.id,
    )],
)
for i, sn in enumerate(public_subnets):
    aws.ec2.RouteTableAssociation(f"sipp-pub-rta-{i}",
        subnet_id=sn.id,
        route_table_id=public_rt.id,
    )

if networking_mode == "nat":
    # NAT gateway in the first public subnet; private subnets route through it
    # so Fargate can reach ECR/S3/Secrets Manager/CloudWatch without being
    # publicly addressable. ~$32/mo; the "endpoints" alternative is cheaper at
    # this scale but adds VPC endpoint resources (owner decision).
    eip = aws.ec2.Eip("sipp-nat-eip", domain="vpc")
    nat = aws.ec2.NatGateway("sipp-nat",
        allocation_id=eip.id,
        subnet_id=public_subnets[0].id,
        tags={"Name": f"sipp-{tenant_id}-nat"},
    )
    private_rt = aws.ec2.RouteTable("sipp-private-rt",
        vpc_id=vpc.id,
        routes=[aws.ec2.RouteTableRouteArgs(
            cidr_block="0.0.0.0/0",
            nat_gateway_id=nat.id,
        )],
    )
else:
    private_rt = aws.ec2.RouteTable("sipp-private-rt",
        vpc_id=vpc.id,
        routes=[],
    )
    # VPC endpoints for every AWS API the tasks need (cheaper than NAT).
    _endpoint_services = {
        "s3":             f"com.amazonaws.{region}.s3",
        "ecr-api":        f"com.amazonaws.{region}.ecr.api",
        "ecr-dkr":        f"com.amazonaws.{region}.ecr.dkr",
        "secretsmanager": f"com.amazonaws.{region}.secretsmanager",
        "logs":           f"com.amazonaws.{region}.logs",
    }
    for _key, _svc in _endpoint_services.items():
        _vpc_endpoint_type = "Gateway" if _key == "s3" else "Interface"
        aws.ec2.VpcEndpoint(f"sipp-ep-{_key}",
            vpc_id=vpc.id,
            service_name=_svc,
            vpc_endpoint_type=_vpc_endpoint_type,
            subnet_ids=None if _key == "s3" else [sn.id for sn in private_subnets],
            route_table_ids=[private_rt.id] if _key == "s3" else None,
            private_dns_enabled=_key != "s3",
        )
for i, sn in enumerate(private_subnets):
    aws.ec2.RouteTableAssociation(f"sipp-priv-rta-{i}",
        subnet_id=sn.id,
        route_table_id=private_rt.id,
    )

# ── Security groups (PR 1, defect 8: no more 5050 open to 0.0.0.0/0) ──────────
# ALB SG: 80 from anywhere (443 once an ACM cert is supplied — owner decision).
alb_sg = aws.ec2.SecurityGroup("sipp-alb-sg",
    vpc_id=vpc.id,
    ingress=[aws.ec2.SecurityGroupIngressArgs(
        protocol="tcp", from_port=80, to_port=80, cidr_blocks=["0.0.0.0/0"],
    )],
    egress=[aws.ec2.SecurityGroupEgressArgs(
        protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"],
    )],
    tags={"Name": f"sipp-{tenant_id}-alb-sg"},
)

# ECS tasks SG: only the ALB may reach 5050.
ecs_sg = aws.ec2.SecurityGroup("sipp-ecs-sg",
    vpc_id=vpc.id,
    ingress=[aws.ec2.SecurityGroupIngressArgs(
        protocol="tcp", from_port=5050, to_port=5050,
        security_groups=[alb_sg.id],
    )],
    egress=[aws.ec2.SecurityGroupEgressArgs(
        protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"],
    )],
    tags={"Name": f"sipp-{tenant_id}-ecs-sg"},
)

# RDS SG: only ECS tasks may connect to 5432.
rds_sg = aws.ec2.SecurityGroup("sipp-rds-sg",
    vpc_id=vpc.id,
    ingress=[aws.ec2.SecurityGroupIngressArgs(
        protocol="tcp", from_port=5432, to_port=5432,
        security_groups=[ecs_sg.id],
    )],
    egress=[aws.ec2.SecurityGroupEgressArgs(
        protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"],
    )],
    tags={"Name": f"sipp-{tenant_id}-rds-sg"},
)

# ── ECR Repositories (PR 1, defect 2: TWO repos — ECR has no push-time
#    auto-create and no path nesting, so the old single `sipp-{tenant}` repo
#    made both deploy.py pushes fail with "repository does not exist") ────────
ecr_repo_dashboard = aws.ecr.Repository("sipp-ecr-dashboard",
    name=ecr_repo_name(tenant_id, "dashboard"),
    image_tag_mutability="MUTABLE",
    # force_delete: without it `pulumi destroy` fails on a non-empty repo
    # ("RepositoryNotEmptyException") — live finding 2026-08-14.
    force_delete=True,
    image_scanning_configuration=aws.ecr.RepositoryImageScanningConfigurationArgs(
        scan_on_push=True,
    ),
    tags={"tenant": tenant_id, "project": "sipp"},
)
ecr_repo_jobs = aws.ecr.Repository("sipp-ecr-jobs",
    name=ecr_repo_name(tenant_id, "jobs"),
    image_tag_mutability="MUTABLE",
    force_delete=True,
    image_scanning_configuration=aws.ecr.RepositoryImageScanningConfigurationArgs(
        scan_on_push=True,
    ),
    tags={"tenant": tenant_id, "project": "sipp"},
)

# ── RDS PostgreSQL (PR 1, defect 5: five databases + admin/app role split) ────
db_subnet_group = aws.rds.SubnetGroup("sipp-db-subnet",
    name=f"sipp-{tenant_id}-db-subnet",
    subnet_ids=[sn.id for sn in private_subnets],
)

# Owner decision (mirror of W10 Azure decision 3): sipp_admin is the RDS master
# user; sipp_app is bootstrapped as an ordinary login by the db-bootstrap task
# (PR 4). Making the app role the master would grant it database/role-creation
# rights and break grant_db_access.py + the read-only role.
rds = aws.rds.Instance("sipp-db",
    identifier=f"sipp-{tenant_id}-db",
    engine="postgres",
    engine_version=rds_engine_version,
    instance_class=rds_instance_class,
    allocated_storage=20,
    db_name="om_db",            # primary DB; the other four are created below
    username=db_admin_user,
    password=db_password,
    db_subnet_group_name=db_subnet_group.name,
    vpc_security_group_ids=[rds_sg.id],
    skip_final_snapshot=rds_skip_final_snapshot,
    # pulumi-aws REQUIRES final_snapshot_identifier when skip_final_snapshot is
    # false (live finding 2026-08-14: the first destroy failed with
    # "final_snapshot_identifier is required"). Only used at delete time.
    final_snapshot_identifier=f"sipp-{tenant_id}-db-final",
    deletion_protection=rds_deletion_protection,
    backup_retention_period=rds_backup_retention_days,
    publicly_accessible=False,
    storage_encrypted=True,
    tags={"tenant": tenant_id, "project": "sipp"},
)

# The four non-primary databases (ar_db, ap_db, office_manager_db, finance_db)
# are created by the db-bootstrap task (scripts/aws-db-bootstrap.py): the AWS
# Pulumi provider has NO RDS Database resource (verified against pulumi-aws
# 6.83.4), so they cannot be declared here — a documented delta from the W12
# handover's "five databases" PR 1 wording.

# ── S3 Bucket ─────────────────────────────────────────────────────────────────
s3_bucket = aws.s3.Bucket("sipp-data",
    bucket=f"sipp-{tenant_id}-data",
    force_destroy=False,
    tags={"tenant": tenant_id},
)

aws.s3.BucketVersioningV2("sipp-data-versioning",
    bucket=s3_bucket.id,
    versioning_configuration=aws.s3.BucketVersioningV2VersioningConfigurationArgs(
        status="Enabled",
    ),
)

# ── Secrets Manager (PR 1, defects 3 + 4) ─────────────────────────────────────
# ONE name set across all three clouds — this is GCP's _SECRET_NAMES verbatim
# (infra/gcp/__main__.py:111-130). The old _AWS_SECRETS list had `llm-api-key`
# (a name used nowhere else) and was missing gemini-api-key, gdrive-token,
# db-postgres-password, db-readonly-password, sunwest-master-pwd, pt-token,
# tesla-*, enphase-*.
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
    "gdrive-token",
    "qbo-creds", "plaid-tokens", "plaid-config",
    "sunwest-creds", "sunwest-master-pwd",
    "ae-credentials", "incorp-credentials",
    "dashboard-secret-key", "dashboard-api-key",
    "mcp-powertrack-tokens",
    "db-postgres-password",
    "db-readonly-password",
    "eia-api-key",
]

# Seed throwaway placeholder values on a brand-new deployment so tasks can boot
# before `deploy.py secrets` uploads real ones. MUST be disabled
# (seedSecretPlaceholders=false) when adopting an existing account — otherwise
# Pulumi would publish a "placeholder" version and break every service that
# reads the current version. The ignore_changes guard is load-bearing: without
# it, the second `pulumi up` after `--action secrets` resets every real
# credential back to "placeholder" (W10 review item, reproduced on AWS).
aws_secrets: dict[str, aws.secretsmanager.Secret] = {}
for _sname in _SECRET_NAMES:
    _s = aws.secretsmanager.Secret(f"secret-{_sname}",
        name=_sname,
        tags={"tenant": tenant_id},
    )
    if seed_secret_placeholders:
        aws.secretsmanager.SecretVersion(f"secret-ver-{_sname}",
            secret_id=_s.id,
            secret_string="placeholder",
            opts=pulumi.ResourceOptions(ignore_changes=["secret_string"]),
        )
    aws_secrets[_sname] = _s


# ── IAM (PR 1, defect 8: execution role split from task role; secrets access
#    enumerated, never `*`) ────────────────────────────────────────────────────
_ecs_assume_role = json.dumps({
    "Version": "2012-10-17",
    "Statement": [{
        "Effect": "Allow",
        "Principal": {"Service": "ecs-tasks.amazonaws.com"},
        "Action": "sts:AssumeRole",
    }],
})

# Execution role: what ECS needs to pull the image and inject secrets/env.
ecs_execution_role = aws.iam.Role("sipp-ecs-execution-role",
    name=f"sipp-{tenant_id}-ecs-execution",
    assume_role_policy=_ecs_assume_role,
    managed_policy_arns=["arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"],
    tags={"tenant": tenant_id},
)

# Secrets access is an explicit enumerated list (the secret names themselves),
# not `"secretsmanager:GetSecretValue"` on `"*"` — the old program granted the
# whole account. The execution role needs GetSecretValue on every referenced
# secret (ECS injects them via valueFrom at task start).
aws.iam.RolePolicy("sipp-ecs-execution-secrets",
    role=ecs_execution_role.name,
    policy=pulumi.Output.all(
        *[aws_secrets[n].arn for n in _SECRET_NAMES]
    ).apply(lambda arns: json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": list(arns),
        }],
    })),
)

# Logs: CreateLogStream/PutLogEvents on the app log group only (created just
# below, before the roles that reference it).
app_log_group = aws.cloudwatch.LogGroup("sipp-app-logs",
    name=f"/sipp/{tenant_id}/app",
    retention_in_days=log_retention_days,
    tags={"tenant": tenant_id, "project": "sipp"},
)

aws.iam.RolePolicy("sipp-ecs-execution-logs",
    role=ecs_execution_role.name,
    policy=app_log_group.arn.apply(lambda arn: json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Action": [
                "logs:CreateLogStream",
                "logs:PutLogEvents",
                "logs:DescribeLogStreams",
            ],
            "Resource": [f"{arn}:*"],
        }],
    })),
)

# Task role: what the runtime itself needs (S3 via s3fs, nothing else for now).
ecs_task_role = aws.iam.Role("sipp-ecs-task-role",
    name=f"sipp-{tenant_id}-ecs-task",
    assume_role_policy=_ecs_assume_role,
    tags={"tenant": tenant_id},
)

aws.iam.RolePolicy("sipp-ecs-task-s3",
    role=ecs_task_role.name,
    policy=s3_bucket.arn.apply(lambda arn: json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Action": [
                "s3:GetObject", "s3:PutObject", "s3:ListBucket",
                "s3:DeleteObject", "s3:GetBucketLocation",
            ],
            "Resource": [f"{arn}", f"{arn}/*"],
        }],
    })),
)

# EventBridge Scheduler -> ECS RunTask role (PR 3).
_scheduler_assume_role = json.dumps({
    "Version": "2012-10-17",
    "Statement": [{
        "Effect": "Allow",
        "Principal": {"Service": "scheduler.amazonaws.com"},
        "Action": "sts:AssumeRole",
    }],
})
scheduler_role = aws.iam.Role("sipp-scheduler-role",
    name=f"sipp-{tenant_id}-scheduler",
    assume_role_policy=_scheduler_assume_role,
    tags={"tenant": tenant_id},
)


# Scheduler -> ECS RunTask + PassRole on the task role only (PR 3). Defined
# after the compute layer so the jobs task definition ARN can be referenced.
# CloudWatch alarm on ERROR/CRITICAL log entries (mirrors the original program).
if enable_log_alerts:
    error_metric_filter = aws.cloudwatch.LogMetricFilter("sipp-error-metric-filter",
        log_group_name=app_log_group.name,
        pattern=(
            '{ ($.severity = "ERROR") || ($.severity = "CRITICAL")'
            ' || ($.level = "error") || ($.level = "critical") }'
        ),
        metric_transformation=aws.cloudwatch.LogMetricFilterMetricTransformationArgs(
            name="ErrorLogCount",
            namespace=f"SIPP/{tenant_id}",
            value="1",
            default_value="0",
        ),
    )

    error_alarm = aws.cloudwatch.MetricAlarm("sipp-error-log-alarm",
        name=f"sipp-{tenant_id}-error-logs",
        comparison_operator="GreaterThanThreshold",
        evaluation_periods=1,
        metric_name="ErrorLogCount",
        namespace=f"SIPP/{tenant_id}",
        period=300,
        statistic="Sum",
        threshold=0,
        alarm_description="SIPP application ERROR/CRITICAL log entries detected",
        treat_missing_data="notBreaching",
        alarm_actions=[alert_sns_arn] if alert_sns_arn else [],
        tags={"tenant": tenant_id},
        opts=pulumi.ResourceOptions(depends_on=[error_metric_filter]),
    )

# ── ECS Cluster ─────────────────────────────────────────────────────────────────
ecs_cluster = aws.ecs.Cluster("sipp-cluster",
    name=f"sipp-{tenant_id}",
    tags={"tenant": tenant_id, "project": "sipp"},
)

# ── Image references (PR 3 digest pinning) ────────────────────────────────────
# Default to the mutable :latest tag; when deploy.py has pinned
# sipp:dashboardImageDigest / sipp:jobsImageDigest, build the digest reference —
# same construction as infra/azure/__main__.py. Without the pin a code-only
# rebuild produces no Pulumi diff and no new deployment rolls.
dashboard_img = ecr_repo_dashboard.repository_url.apply(
    lambda url: f"{url}@{dashboard_image_digest}" if dashboard_image_digest
    else f"{url}:latest"
)
jobs_img = ecr_repo_jobs.repository_url.apply(
    lambda url: f"{url}@{jobs_image_digest}" if jobs_image_digest
    else f"{url}:latest"
)

pg_host = rds.endpoint.apply(lambda e: e.split(":")[0])
# rds.endpoint is "host:port"; the runtime contract (db/connection.py and the
# bootstrap script) expects host-only DB_HOST with DB_PORT separate — verified
# live 2026-08-14 when the bootstrap task died resolving "...rds.amazonaws.com:5432".
# The Azure program's fully_qualified_domain_name is already host-only.


# ── Compute layer (PR 3) ──────────────────────────────────────────────────────
# Gated by skipCloudRun so `--action all` phase 1 can provision base infra
# before any image exists (ECS validates image accessibility at create).
# ───────────────────────────────────────────────────────────────────────────────

# Env-var -> Secrets Manager name, matching what scripts/cloud-entrypoint.sh
# materialises (its SECRET_* env contract) plus the DB/dashboard value secrets.
_SECRET_ENV_MAP = [
    ("DB_PASSWORD",                  "db-password"),
    ("GOOGLE_CREDENTIALS_JSON",      "google-credentials"),
    ("SECRET_GMAIL_TOKEN_OM",        "token-om"),
    ("SECRET_GMAIL_TOKEN_AR",        "token-ar"),
    ("SECRET_GMAIL_TOKEN_AP",        "token-ap"),
    ("SECRET_GMAIL_TOKEN_INVOICING", "token-invoicing"),
    ("SECRET_GMAIL_TOKEN_CASH",      "token-cash"),
    ("SECRET_GDRIVE_TOKEN",          "gdrive-token"),
    ("SECRET_QBO_CREDS",             "qbo-creds"),
    ("SECRET_PLAID_TOKENS",          "plaid-tokens"),
    ("SECRET_PLAID_CONFIG",          "plaid-config"),
    ("SECRET_SUNWEST_CREDS",         "sunwest-creds"),
    ("AE_CREDENTIALS",               "ae-credentials"),
    ("INCORP_CREDS",                 "incorp-credentials"),
    ("SECRET_MCP_POWERTRACK_TOKENS", "mcp-powertrack-tokens"),
    ("PT_TOKEN",                     "pt-token"),
    ("TESLA_CLIENT_ID",              "tesla-client-id"),
    ("TESLA_CLIENT_SECRET",          "tesla-client-secret"),
    ("TESLA_REFRESH_TOKEN",          "tesla-refresh-token"),
    ("ENPHASE_API_KEY",              "enphase-api-key"),
    ("ENPHASE_CLIENT_ID",            "enphase-client-id"),
    ("ENPHASE_CLIENT_SECRET",        "enphase-client-secret"),
    ("ENPHASE_REFRESH_TOKEN",        "enphase-refresh-token"),
    ("SECRET_EIA_API_KEY",           "eia-api-key"),
    ("DASHBOARD_SECRET_KEY",         "dashboard-secret-key"),
    ("DASHBOARD_API_KEY",            "dashboard-api-key"),
    ("GEMINI_API_KEY",               "gemini-api-key"),
    ("DB_READONLY_PASSWORD",         "db-readonly-password"),
]


def _common_env(dashboard_url: str | None = None) -> list[dict]:
    """Plain (non-secret) env shared by every container.

    dashboard_url is passed as a resolved string (the ALB DNS name) so the
    dashboard service and jobs can probe each other the way GCP's
    DASHBOARD_URL does.
    """
    env = [
        {"name": "CLOUD_PLATFORM", "value": "aws"},
        {"name": "LOG_FORMAT", "value": "json"},
        {"name": "LOG_LEVEL", "value": log_level},
        {"name": "DB_HOST", "value": pg_host},
        {"name": "DB_PORT", "value": "5432"},
        {"name": "DB_USER", "value": "sipp_app"},
        {"name": "DB_SSLMODE", "value": "require"},
        {"name": "S3_BUCKET", "value": s3_bucket.bucket},
    ]
    if dashboard_url:
        env.append({"name": "DASHBOARD_URL", "value": dashboard_url})
    return env


def _container_defs(container_name: str, image: object, cpu: str, memory: str,
                    env: list, secret_map: list | None = None, *,
                    port_mappings: int | None = None,
                    command: list | None = None,
                    log_prefix: str) -> object:
    """Build a containerDefinitions JSON string.

    ``image``, any env entry whose ``value`` is a pulumi.Output, and every
    secret ARN (``aws_secrets[s].arn`` is an Output) are resolved together in
    one Output.all + apply and substituted into the JSON — the secrets
    ``valueFrom`` fields are full Secrets Manager ARNs at runtime (ECS
    requires the full ARN form), never pulumi Output objects.
    """
    secret_pairs: list[tuple[str, str]] = secret_map or _SECRET_ENV_MAP
    # Collect the Outputs to resolve, in a deterministic order: image first,
    # then env values in list order, then secret ARNs in secret order, then the
    # app log group name (awslogs-group in the log configuration).
    out_slots: list[tuple[str, int]] = []  # (kind, position) -> outputs index
    outputs: list = []
    if isinstance(image, pulumi.Output):
        out_slots.append(("image", len(outputs)))
        outputs.append(image)
    for idx, item in enumerate(env):
        if isinstance(item["value"], pulumi.Output):
            out_slots.append((f"env:{idx}", len(outputs)))
            outputs.append(item["value"])
    for s_idx, (_n, _sname) in enumerate(secret_pairs):
        out_slots.append((f"secret:{s_idx}", len(outputs)))
        outputs.append(aws_secrets[_sname].arn)
    out_slots.append(("loggroup", len(outputs)))
    outputs.append(app_log_group.name)

    def _resolve_slot(kind: str, resolved: list) -> object:
        for _kind, _pos in out_slots:
            if _kind == kind:
                return resolved[_pos]
        return None

    def _build(*resolved: object) -> str:
        resolved = list(resolved)
        im = str(_resolve_slot("image", resolved)) if isinstance(image, pulumi.Output) \
            else str(image)
        env_final: list[dict] = []
        for idx, item in enumerate(env):
            val: object = item["value"]
            if isinstance(val, pulumi.Output):
                val = _resolve_slot(f"env:{idx}", resolved)
            env_final.append({"name": item["name"], "value": str(val)})
        secrets = [
            {"name": n, "valueFrom": str(_resolve_slot(f"secret:{i}", resolved))}
            for i, (n, _s) in enumerate(secret_pairs)
        ]
        log_group_name = str(_resolve_slot("loggroup", resolved))
        container: dict = {
            "name": container_name,
            "image": im,
            "essential": True,
            "environment": env_final,
            "secrets": secrets,
            "logConfiguration": {
                "logDriver": "awslogs",
                "options": {
                    "awslogs-group": log_group_name,
                    "awslogs-region": region,
                    "awslogs-stream-prefix": log_prefix,
                },
            },
        }
        if port_mappings is not None:
            container["portMappings"] = [
                {"containerPort": port_mappings, "protocol": "tcp"},
            ]
        if command is not None:
            container["command"] = command
        return json.dumps([container])

    if outputs:
        return pulumi.Output.all(*outputs).apply(lambda res: _build(*res))
    return _build()


if not skip_cloud_run:
    # ── Dashboard task definition ─────────────────────────────────────────────
    # The dashboard needs the full credential-file set too: cloud-entrypoint.sh
    # materialises them and the dashboard's on-demand agent runs (when wired)
    # reuse the same files. DASHBOARD_URL for the dashboard itself is set at
    # the service level by deploy.py --action verify probes; jobs get it below.
    dashboard_td = aws.ecs.TaskDefinition("sipp-dashboard-td",
        family=f"sipp-{tenant_id}-dashboard",
        cpu="512",
        memory="1024",
        network_mode="awsvpc",
        requires_compatibilities=["FARGATE"],
        execution_role_arn=ecs_execution_role.arn,
        task_role_arn=ecs_task_role.arn,
        container_definitions=_container_defs(
            "dashboard", dashboard_img, "512", "1024",
            _common_env(), log_prefix="dashboard",
            port_mappings=5050,
        ),
        tags={"tenant": tenant_id, "project": "sipp"},
    )


    # ── ALB + target group + listener + service ─────────────────────────────
    alb = aws.lb.LoadBalancer("sipp-alb",
        name=aws_name("sipp", tenant_id, "alb", 32),
        internal=False,
        load_balancer_type="application",
        security_groups=[alb_sg.id],
        subnets=[sn.id for sn in public_subnets],
        tags={"tenant": tenant_id, "project": "sipp"},
    )

    tg = aws.lb.TargetGroup("sipp-tg",
        name=aws_name("sipp", tenant_id, "tg", 32),
        port=5050,
        protocol="HTTP",
        vpc_id=vpc.id,
        target_type="ip",
        health_check=aws.lb.TargetGroupHealthCheckArgs(
            path="/health",
            port="5050",
            protocol="HTTP",
            healthy_threshold=3,
            unhealthy_threshold=3,
            interval=30,
            timeout=5,
            matcher="200",
        ),
        tags={"tenant": tenant_id, "project": "sipp"},
    )

    aws.lb.Listener("sipp-alb-listener",
        load_balancer_arn=alb.arn,
        port=80,
        protocol="HTTP",
        default_actions=[aws.lb.ListenerDefaultActionArgs(
            type="forward",
            target_group_arn=tg.arn,
        )],
    )

    # ── Jobs task definition ────────────────────────────────────────────────
    # DASHBOARD_URL is the ALB DNS name so infra_check's dashboard probe has a
    # real target on AWS (the same env the Azure jobs carry). Resolved after
    # the ALB below exists — pulumi orders the dependency, no cycle.
    jobs_td = aws.ecs.TaskDefinition("sipp-jobs-td",
        family=f"sipp-{tenant_id}-jobs",
        cpu="1024",
        memory="2048",
        network_mode="awsvpc",
        requires_compatibilities=["FARGATE"],
        execution_role_arn=ecs_execution_role.arn,
        task_role_arn=ecs_task_role.arn,
        container_definitions=alb.dns_name.apply(
            lambda dns: _container_defs(
                "jobs", jobs_img, "1024", "2048",
                _common_env(dashboard_url=f"http://{dns}"),
                log_prefix="jobs",
            )),
        tags={"tenant": tenant_id, "project": "sipp"},
    )

    # ── DB bootstrap task definition (PR 4) ─────────────────────────────────
    # Runs the whole schema/stamp/grant chain INSIDE the VPC (RDS is not
    # publicly reachable): CREATE EXTENSION vector per DB, create the missing
    # databases, create/refresh sipp_app + sipp_readonly, db_migrate.py upgrade
    # head as sipp_admin, grant + verify, verify_migration_state. Launched with
    # `aws ecs run-task` and polled to a terminal state by deploy.py (PR 5).
    bootstrap_td = aws.ecs.TaskDefinition("sipp-bootstrap-td",
        family=f"sipp-{tenant_id}-bootstrap",
        cpu="512",
        memory="1024",
        network_mode="awsvpc",
        requires_compatibilities=["FARGATE"],
        execution_role_arn=ecs_execution_role.arn,
        task_role_arn=ecs_task_role.arn,
        container_definitions=_container_defs(
            "bootstrap", jobs_img, "512", "1024",
            [
                *_common_env(),
                {"name": "DB_DDL_USER", "value": db_admin_user},
                {"name": "DB_ADMIN_USER", "value": db_admin_user},
            ],
            secret_map=[
                ("DB_PASSWORD", "db-password"),
                ("DB_ADMIN_PASSWORD", "db-postgres-password"),
                ("DB_READONLY_PASSWORD", "db-readonly-password"),
            ],
            command=["python3", "scripts/aws-db-bootstrap.py"],
            log_prefix="bootstrap",
        ),
        tags={"tenant": tenant_id, "project": "sipp"},
    )

    dashboard_service = aws.ecs.Service("sipp-dashboard-service",
        name=f"sipp-{tenant_id}-dashboard",
        cluster=ecs_cluster.arn,
        task_definition=dashboard_td.arn,
        desired_count=1,
        launch_type="FARGATE",
        network_configuration=aws.ecs.ServiceNetworkConfigurationArgs(
            assign_public_ip=False,
            security_groups=[ecs_sg.id],
            subnets=[sn.id for sn in private_subnets],
        ),
        load_balancers=[aws.ecs.ServiceLoadBalancerArgs(
            container_name="dashboard",
            container_port=5050,
            target_group_arn=tg.arn,
        )],
        tags={"tenant": tenant_id, "project": "sipp"},
    )

    # ── EventBridge Scheduler (PR 3) ────────────────────────────────────────
    # 6-field cron dialect (1=Sunday), verified against
    # https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html.
    # Each schedule Runs a Fargate task from the jobs task definition with an
    # AGENT_MODULE override (derived agents) or a command override (script jobs)
    # — the ECS equivalent of GCP's HTTP-body reuse and Azure's per-job Jobs.
    scheduler_group = aws.scheduler.ScheduleGroup("sipp-schedule-group",
        name=f"sipp-{tenant_id}-schedules",
    )

    aws.iam.RolePolicy("sipp-scheduler-run-task",
        role=scheduler_role.name,
        policy=pulumi.Output.all(jobs_td.arn, ecs_cluster.arn, ecs_task_role.arn).apply(
            lambda arns: json.dumps({
                "Version": "2012-10-17",
                "Statement": [
                    {"Effect": "Allow", "Action": "ecs:RunTask",
                     "Resource": [arns[0], arns[1]]},
                    {"Effect": "Allow", "Action": "iam:PassRole",
                     "Resource": arns[2]},
                ],
            })
        ),
    )

    _agent_jobs = cloud_jobs(load_agents(), schedule_utc_offset_hours)

    # jobsPaused uses the Schedule `state` field (DISABLED) — EventBridge
    # REJECTS a never-firing cron expression ("will never schedule an
    # invocation", live finding 2026-08-14). The real cron stays in the
    # schedule, so resume simply re-enables.
    _schedule_state = "DISABLED" if jobs_paused else "ENABLED"

    def _schedule_target(job_spec: dict) -> aws.scheduler.ScheduleTargetArgs:
        override = (
            {"environment": [{"name": "AGENT_MODULE", "value": job_spec["agent_module"]}]}
            if job_spec.get("agent_module")
            else {"command": job_spec["args"]}
        )
        return aws.scheduler.ScheduleTargetArgs(
            arn=ecs_cluster.arn,
            role_arn=scheduler_role.arn,
            input=json.dumps({"containerOverrides": [
                {"name": "jobs", **override},
            ]}),
            ecs_parameters=aws.scheduler.ScheduleTargetEcsParametersArgs(
                task_definition_arn=jobs_td.arn,
                launch_type="FARGATE",
                network_configuration=aws.scheduler.ScheduleTargetEcsParametersNetworkConfigurationArgs(
                    subnets=[sn.id for sn in private_subnets],
                    security_groups=[ecs_sg.id],
                ),
            ),
        )

    _schedule_names: list[str] = []
    for job in _agent_jobs:
        if job["trigger"] != "Schedule":
            continue  # manual agents: no EventBridge schedule
        aws.scheduler.Schedule(f"schedule-{job['key']}",
            name=job["name"],
            group_name=scheduler_group.name,
            schedule_expression=f"cron({job['cron6']})",
            state=_schedule_state,
            flexible_time_window=aws.scheduler.ScheduleFlexibleTimeWindowArgs(mode="OFF"),
            target=_schedule_target(job),
        )
        _schedule_names.append(job["name"])

    for sj in SCRIPT_JOBS:
        aws.scheduler.Schedule(f"schedule-{sj['name']}",
            name=sj["name"],
            group_name=scheduler_group.name,
            schedule_expression=f"cron({sj['cron6']})",
            state=_schedule_state,
            flexible_time_window=aws.scheduler.ScheduleFlexibleTimeWindowArgs(mode="OFF"),
            target=_schedule_target(sj),
        )
        _schedule_names.append(sj["name"])

    pulumi.export("dashboardUrl", alb.dns_name)
    pulumi.export("ecsDashboardServiceName", dashboard_service.name)
    pulumi.export("jobNames", _schedule_names)
    pulumi.export("dbBootstrapTaskDefinitionArn", bootstrap_td.arn)
    pulumi.export("schedulerGroupName", scheduler_group.name)

# ── Stack outputs (ungated — base infra exists in both phases) ───────────────
pulumi.export("region",                region)
pulumi.export("vpcId",                 vpc.id)
pulumi.export("subnetIds",             [sn.id for sn in private_subnets])
pulumi.export("securityGroupId",       ecs_sg.id)
pulumi.export("ecrRepoDashboard",      ecr_repo_dashboard.repository_url)
pulumi.export("ecrRepoJobs",           ecr_repo_jobs.repository_url)
pulumi.export("rdsEndpoint",           rds.endpoint)
pulumi.export("s3Bucket",              s3_bucket.bucket)
pulumi.export("ecsClusterArn",         ecs_cluster.arn)
pulumi.export("ecsTaskRoleArn",        ecs_task_role.arn)
pulumi.export("ecsExecutionRoleArn",   ecs_execution_role.arn)
pulumi.export("appLogGroupName",       app_log_group.name)
pulumi.export("appLogGroupArn",        app_log_group.arn)

