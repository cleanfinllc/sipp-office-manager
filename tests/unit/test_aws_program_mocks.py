"""Pulumi mock-run of the AWS program — proves it imports and registers.

Guarded by ``pytest.importorskip("pulumi_aws")`` because the test instantiates
the real pulumi-aws *Args classes — the only way an invalid kwarg is caught
(raises TypeError at import, so ``pulumi preview`` never reaches AWS). Run
locally with the pinned SDK:

    .w10venv/bin/python -m pytest tests/unit/test_aws_program_mocks.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip("pulumi_aws")

from pulumi import runtime


class _Mocks(runtime.Mocks):
    seen: list[tuple[str, str]] = []
    inputs: dict[tuple[str, str], dict] = {}

    def new_resource(self, args):
        _Mocks.seen.append((args.typ, args.name))
        _Mocks.inputs[(args.typ, args.name)] = dict(args.inputs)
        outs = dict(args.inputs)
        if args.typ == "aws:rds/instance:Instance":
            # Realistic endpoint (host:port) so the program's pg_host split —
            # DB_HOST must be host-only (live finding 2026-08-14) — is exercised.
            outs["endpoint"] = f"{args.name}.mock.us-west-2.rds.amazonaws.com:5432"
        return f"{args.name}_id", outs

    def call(self, args):
        return {}, []


def test_aws_program_imports_and_registers():
    asyncio.run(_run_program())
    _assert_full_program()


def test_skip_cloud_run_provisions_base_infra_only():
    """deploy.py --action all phase 1 sets sipp:skipCloudRun=true.

    The program must then create NO task definition, NO ALB, NO service, NO
    EventBridge schedule — those reference images that do not exist yet. The
    base infra (VPC, ECR, RDS, S3, secrets, IAM, cluster) must still be created.
    """
    asyncio.run(_run_program(extra_config={"sipp:skipCloudRun": "true"},
                             project="skiptest"))
    types = {typ for typ, _ in _Mocks.seen}
    assert "aws:ecs/taskDefinition:TaskDefinition" not in types
    assert "aws:lb/loadBalancer:LoadBalancer" not in types
    assert "aws:ecs/service:Service" not in types
    assert "aws:scheduler/schedule:Schedule" not in types
    assert "aws:ec2/vpc:Vpc" in types
    assert "aws:ecr/repository:Repository" in types
    assert "aws:rds/instance:Instance" in types
    assert "aws:secretsmanager/secret:Secret" in types
    assert "aws:ecs/cluster:Cluster" in types


async def _run_program(extra_config: dict | None = None, project: str = "project") -> None:
    from pulumi.runtime import settings

    _Mocks.seen = []
    _Mocks.inputs = {}
    # A distinct project name per run keeps URNs unique when the module is
    # executed more than once in a pytest process.
    runtime.set_mocks(_Mocks(), project=project, stack="stack")
    runtime.set_all_config({
        "sipp:dbPassword": "test-secret",
        "sipp:tenantId": "test",
        **(extra_config or {}),
    })
    path = Path(__file__).resolve().parents[2] / "infra" / "aws" / "__main__.py"
    spec = importlib.util.spec_from_file_location(f"aws_main_{project}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # TypeError here = an invalid kwarg / defect

    # register_resource is fire-and-forget (ensure_future); drain the pending
    # asyncio tasks so the mock monitor actually runs and output apply()s
    # resolve. New tasks can be created while draining (output resolution,
    # apply callbacks), so loop until nothing is left.
    manager = settings._get_rpc_manager()
    loop = asyncio.get_event_loop()
    while True:
        manager.rpcs.clear()
        pending = [t for t in asyncio.all_tasks(loop) if t is not asyncio.current_task()]
        if not pending:
            break
        results = await asyncio.gather(*pending, return_exceptions=True)
        # A swallowed task exception is a silently-missing resource: the
        # dashboard app's output translation failed here for months and the
        # test stayed green because gather() ate the AssertionError.
        for r in results:
            if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
                raise r

def _assert_full_program() -> None:
    types = {typ for typ, _ in _Mocks.seen}

    # ── PR 1 substrate ──────────────────────────────────────────────────────
    assert "aws:ec2/vpc:Vpc" in types
    assert "aws:ec2/subnet:Subnet" in types
    assert "aws:ec2/internetGateway:InternetGateway" in types
    assert "aws:ec2/natGateway:NatGateway" in types
    # 3 security groups (alb / ecs / rds).
    sg_names = [n for t, n in _Mocks.seen if t == "aws:ec2/securityGroup:SecurityGroup"]
    assert len(sg_names) == 3, sg_names
    # TWO ECR repos (defect 2 fix).
    repo_inputs = [v for (t, n), v in _Mocks.inputs.items()
                   if t == "aws:ecr/repository:Repository"]
    assert len(repo_inputs) == 2
    repo_names = {v.get("name") for v in repo_inputs}
    assert {"sipp-test/dashboard", "sipp-test/jobs"} <= repo_names
    # RDS: sipp_admin master, not sipp_app.
    rds_inputs = [v for (t, n), v in _Mocks.inputs.items()
                  if t == "aws:rds/instance:Instance"]
    assert len(rds_inputs) == 1
    assert rds_inputs[0].get("username") == "sipp_admin"
    # 29 secrets, one gated version each (ignore_changes checked by the
    # importability test via AST; here we assert the version resources exist).
    assert len([t for t, _ in _Mocks.seen
                if t == "aws:secretsmanager/secret:Secret"]) == 29
    assert len([t for t, _ in _Mocks.seen
                if t == "aws:secretsmanager/secretVersion:SecretVersion"]) == 29
    # IAM roles: execution + task + scheduler.
    assert len([t for t, _ in _Mocks.seen if t == "aws:iam/role:Role"]) == 3
    # Execution-role secrets policy enumerates names — never `"*"`.
    secrets_policy = [v for (t, n), v in _Mocks.inputs.items()
                      if t == "aws:iam/rolePolicy:RolePolicy"
                      and n.startswith("sipp-ecs-execution-secrets")]
    assert secrets_policy, "no execution-role secrets policy"
    policy = json.loads(secrets_policy[0]["policy"])
    stmt = policy["Statement"][0]
    assert stmt["Action"] == "secretsmanager:GetSecretValue"
    assert "*" not in stmt["Resource"]


    # ── PR 3 compute ────────────────────────────────────────────────────────
    td_names = [n for t, n in _Mocks.seen
                if t == "aws:ecs/taskDefinition:TaskDefinition"]
    assert len(td_names) == 3, td_names  # dashboard + jobs + bootstrap
    # Every task definition is Fargate + awsvpc and carries ECS secrets
    # valueFrom entries + awslogs configuration.
    for name in td_names:
        inputs = _Mocks.inputs[("aws:ecs/taskDefinition:TaskDefinition", name)]
        assert inputs.get("requiresCompatibilities") == ["FARGATE"], name
        assert inputs.get("networkMode") == "awsvpc", name
        container_defs = json.loads(inputs["containerDefinitions"])
        assert len(container_defs) == 1
        cd = container_defs[0]
        assert cd["logConfiguration"]["logDriver"] == "awslogs"
        assert cd["logConfiguration"]["options"]["awslogs-region"]
        assert cd["secrets"], f"{name}: no ECS secrets valueFrom entries"
        for s in cd["secrets"]:
            assert s.get("valueFrom"), f"{name}: secret without valueFrom"

    # ALB + target group + listener + service.
    assert "aws:lb/loadBalancer:LoadBalancer" in types
    tg_inputs = [v for (t, n), v in _Mocks.inputs.items()
                 if t == "aws:lb/targetGroup:TargetGroup"]
    assert len(tg_inputs) == 1
    assert tg_inputs[0]["healthCheck"]["path"] == "/health"
    assert "aws:lb/listener:Listener" in types
    svc_inputs = [v for (t, n), v in _Mocks.inputs.items()
                  if t == "aws:ecs/service:Service"]
    assert len(svc_inputs) == 1
    assert svc_inputs[0]["launchType"] == "FARGATE"
    assert svc_inputs[0]["networkConfiguration"]["assignPublicIp"] is False

    # EventBridge: 17 scheduled agents + 5 script jobs = 22 schedules (the 4
    # manual agents get no schedule). Every cron is 6-field.
    sched_inputs = [(n, v) for (t, n), v in _Mocks.inputs.items()
                    if t == "aws:scheduler/schedule:Schedule"]
    assert len(sched_inputs) == 22, f"expected 22 schedules, got {len(sched_inputs)}"
    for name, inputs in sched_inputs:
        expr = inputs["scheduleExpression"]
        assert expr.startswith("cron("), name
        fields = expr[5:-1].split()
        assert len(fields) == 6, f"{name}: {expr}"
        assert inputs["flexibleTimeWindow"]["mode"] == "OFF", name
        # jobsPaused uses the Schedule state field, never a never-firing cron
        # (EventBridge rejects those — live finding 2026-08-14).
        assert inputs.get("state") in ("ENABLED", "DISABLED"), name
        target = inputs["target"]
        assert target["ecsParameters"]["launchType"] == "FARGATE", name
        override = json.loads(target["input"])
        assert override["containerOverrides"][0]["name"] == "jobs"

