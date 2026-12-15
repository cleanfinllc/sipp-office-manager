"""Static guards that the AWS Pulumi program is wired correctly.

Runs in CI without the large ``pulumi-aws`` wheel (same rationale as the Azure
importability test). Every guard was designed against a defect listed in the
W12 handover and was shown to FAIL on the pre-fix source where noted.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "infra" / "aws" / "__main__.py"
REQS = ROOT / "infra" / "aws" / "requirements.txt"
YAML = ROOT / "infra" / "aws" / "Pulumi.yaml"
JOBLIST = ROOT / "infra" / "aws" / "aws_joblist.py"


def _tree(path: Path = PROGRAM) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _dotted(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _calls_named(tree: ast.Module, name: str) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _dotted(n.func) == name]


# ── PR 0: the program loads ──────────────────────────────────────────────────

def test_pulumi_yaml_loadable_shape():
    """Defect 1: a top-level `config:` schema block (type:/default:) is only
    valid in Pulumi.template.yaml; as a real Pulumi.yaml it made
    `pulumi -C infra/aws stack ls` fail with 'Configuration key
    sipp:alertSnsArn is not namespaced...'. Verified failing at HEAD."""
    yaml_text = YAML.read_text(encoding="utf-8")
    assert not re.search(r"^config:\s*$", yaml_text, re.MULTILINE)
    assert "type: string" not in yaml_text
    assert "default: us-east-1" not in yaml_text


def test_requirements_pinned():
    """An unpinned major lets a renamed resource break the program silently
    (W10 PR 0 lesson)."""
    reqs = REQS.read_text(encoding="utf-8")
    assert re.search(r"pulumi-aws==[\d.]+", reqs), reqs
    assert "pulumi-aws>=" not in reqs


# ── PR 1: substrate ──────────────────────────────────────────────────────────

def test_two_ecr_repos_dashboard_and_jobs():
    """Defect 2: one `sipp-{tenant}` repo made both deploy.py pushes fail
    (ECR has no push-time auto-create). TWO repos, names containing `/`."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert src.count("aws.ecr.Repository(") == 2
    assert "ecr_repo_dashboard" in src and "ecr_repo_jobs" in src
    assert "ecrRepoUrl" not in src  # old single-repo export is gone


def test_secret_seeding_gated_and_ignore_changes():
    """Defect 3: without seedSecretPlaceholders gating + ignore_changes, the
    second `pulumi up` resets every real credential to 'placeholder'."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert 'cfg.get_bool("seedSecretPlaceholders")' in src
    versions = _calls_named(_tree(), "aws.secretsmanager.SecretVersion")
    assert versions, "no SecretVersion resources"
    for call in versions:
        opts = next((kw.value for kw in call.keywords if kw.arg == "opts"), None)
        assert opts is not None and _dotted(opts.func) == "pulumi.ResourceOptions", \
            "SecretVersion without pulumi.ResourceOptions (no ignore_changes guard)"
        assert "ignore_changes" in src


def test_secret_names_unified_with_gcp():
    """Defect 4: _AWS_SECRETS had `llm-api-key` (used nowhere else) and was
    missing gemini-api-key/gdrive-token/db-postgres-password/db-readonly-password/
    sunwest-master-pwd/pt-token/tesla-*/enphase-*. One name set across clouds."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert '"llm-api-key"' not in src  # quoted: not a literal secret entry
    for want in ("gemini-api-key", "gdrive-token", "db-postgres-password",
                 "db-readonly-password", "sunwest-master-pwd", "pt-token",
                 "tesla-client-id", "enphase-api-key"):
        assert f'"{want}"' in src, f"missing secret {want}"


def test_rds_master_is_sipp_admin():
    """Defect 5: sipp_app was the RDS master user (same trap Azure rejected).
    sipp_admin is the administrator login (username=db_admin_user, which
    defaults to sipp_admin)."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert "username=db_admin_user" in src
    assert 'cfg.get("dbAdminUser") or "sipp_admin"' in src
    assert "username=\"sipp_app\"" not in src


def test_rds_has_deletion_protection_and_backup_surface():
    """Defect 5 (flag): skip_final_snapshot=True with no backup config on a
    production database was surfaced to the owner; the program now carries the
    config surface."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert 'cfg.get_bool("rdsDeletionProtection")' in src
    assert 'cfg.get_int("rdsBackupRetentionDays")' in src


def test_network_sg_no_5050_wide_open():
    """Defect 8: the old SG opened 5050 to 0.0.0.0/0 with nothing listening.
    The ECS SG must scope 5050 to the ALB security group."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert 'from_port=5050, to_port=5050,\n        security_groups=[alb_sg.id]' in src
    assert 'from_port=5050, to_port=5050, cidr_blocks=["0.0.0.0/0"]' not in src


def test_iam_roles_split_and_secrets_enumerated():
    """Defect 8: one role did both execution + task duty with
    secretsmanager:GetSecretValue on '*'. Now execution/task/scheduler roles,
    and the secrets policy enumerates the secret names."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert 'secretsmanager:GetSecretValue' in src
    assert 'Resource": list(arns)' in src  # enumerated, not "*"
    assert src.count('aws.iam.Role("') == 3


def test_program_reads_skip_cloud_run():
    """deploy.py --action all phase 1 sets sipp:skipCloudRun=true; a program
    that never reads it creates task defs/ALB/schedules against an empty ECR
    and the first `pulumi up` of a fresh tenant fails at image validation."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert 'cfg.get_bool("skipCloudRun")' in src
    assert "if not skip_cloud_run:" in src


def test_networking_mode_owner_surface():
    assert 'cfg.get("networkingMode") or "nat"' in PROGRAM.read_text(encoding="utf-8")


# ── PR 3: compute ────────────────────────────────────────────────────────────

def test_runtime_env_uses_cloud_platform_not_cloud_run():
    src = PROGRAM.read_text(encoding="utf-8")
    assert '"CLOUD_PLATFORM", "value": "aws"' in src
    assert '"CLOUD_RUN"' not in src


def test_ecs_secrets_use_value_from_arn():
    """ECS task-definition secrets use the valueFrom ARN form (not `value`) —
    verified against AWS docs: full Secrets Manager ARN required."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert '"valueFrom":' in src
    assert "aws_secrets[_sname].arn" in src


def test_dashboard_health_check_target():
    src = PROGRAM.read_text(encoding="utf-8")
    assert 'path="/health"' in src


def test_db_host_is_host_only():
    """Live finding 2026-08-14: rds.endpoint is 'host:port' but the runtime
    contract (db/connection.py, bootstrap script) expects host-only DB_HOST
    with DB_PORT separate. The bootstrap task and /health both died resolving
    '...:5432' — this guard keeps the split in place."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert 'e.split(":")[0]' in src
    assert '"DB_PORT", "value": "5432"' in src


def test_scheduler_target_wired_to_cluster_and_role():
    """The EventBridge target must reference the cluster ARN and scheduler
    role ARN (the mock cannot resolve ARNs, so this is the offline guard)."""
    src = PROGRAM.read_text(encoding="utf-8")
    assert "arn=ecs_cluster.arn" in src
    assert "role_arn=scheduler_role.arn" in src
    assert "input=json.dumps" in src


# ── PR 2: job list ───────────────────────────────────────────────────────────

def test_joblist_imported_by_program():
    src = PROGRAM.read_text(encoding="utf-8")
    assert "cloud_jobs" in src and "SCRIPT_JOBS" in src


def test_joblist_uses_six_field_cron():
    src = JOBLIST.read_text(encoding="utf-8")
    assert 'f"{minute} {shifted} * * {_ANY_DOW} *"' in src   # daily: 6 fields
    assert "1=Sunday" in src or '"sunday": 1' in src


def test_pulumi_example_yaml_exists():
    assert (ROOT / "infra" / "aws" / "Pulumi.example.yaml").exists()
