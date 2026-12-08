"""Pulumi mock-run of the Azure program — proves it imports and registers.

Guarded by ``pytest.importorskip("pulumi_azure_native")`` because the test
instantiates the real azure-native *Args classes — the only way an invalid
kwarg like the old ``secret_value=`` is caught (it raised TypeError at import,
so ``pulumi preview`` never reached Azure). Run locally with the pinned SDK:

    .w10venv/bin/python -m pytest tests/unit/test_azure_program_mocks.py
"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("pulumi_azure_native")

from pulumi import runtime  # noqa: E402


class _Mocks(runtime.Mocks):
    seen: list[tuple[str, str]] = []
    inputs: dict[tuple[str, str], dict] = {}

    def new_resource(self, args):
        _Mocks.seen.append((args.typ, args.name))
        _Mocks.inputs[(args.typ, args.name)] = dict(args.inputs)
        return f"{args.name}_id", dict(args.inputs)

    def call(self, args):
        if args.token == "azure-native:authorization:getClientConfig":
            return {
                "tenantId": "00000000-0000-0000-0000-000000000001",
                "objectId": "00000000-0000-0000-0000-000000000002",
                "subscriptionId": "00000000-0000-0000-0000-000000000003",
            }, []
        if args.token == "azure-native:containerregistry:listRegistryCredentials":
            return {"username": "u", "passwords": [{"value": "p"}]}, []
        return {}, []


def test_azure_program_imports_and_registers():
    asyncio.run(_run_program())
    _assert_full_program()


def test_skip_cloud_run_provisions_base_infra_only():
    """deploy.py --action all phase 1 sets sipp:skipCloudRun=true.

    The program must then create NO ContainerApp and NO Job — both validate
    image accessibility at create, and phase 1 runs before any image exists in
    the ACR. The base infra (KV, Postgres, CAE, ACR) must still be created.
    The GCP program has honored this since day one; the Azure program silently
    ignored it, which broke first-tenant `--action all` deploys.
    """
    asyncio.run(_run_program(extra_config={"sipp:skipCloudRun": "true"},
                             project="skiptest"))
    types = {typ for typ, _ in _Mocks.seen}
    assert "azure-native:app:ContainerApp" not in types
    assert "azure-native:app:Job" not in types
    assert "azure-native:keyvault:Vault" in types
    assert "azure-native:dbforpostgresql:Server" in types
    assert "azure-native:app:ManagedEnvironment" in types
    assert "azure-native:containerregistry:Registry" in types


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
    path = Path(__file__).resolve().parents[2] / "infra" / "azure" / "__main__.py"
    spec = importlib.util.spec_from_file_location(f"azure_main_{project}", path)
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
    assert "azure-native:dbforpostgresql:Server" in types
    assert "azure-native:dbforpostgresql:FlexibleServer" not in types
    assert "azure-native:keyvault:Vault" in types
    assert "azure-native:app:ContainerApp" in types
    assert "azure-native:app:Job" in types

    # ── PR 2: identity + Key Vault wiring ───────────────────────────────────
    # Key Vault has two access policies (identity read + deployer write) and
    # explicit RBAC-off.
    vault_inputs = _Mocks.inputs[("azure-native:keyvault:Vault", "sipp-kv")]
    props = vault_inputs["properties"]
    assert props.get("enableRbacAuthorization") is False
    policies = props["accessPolicies"]
    assert len(policies) == 2, f"expected 2 access policies, got {len(policies)}"

    # ContainerApp and every Job carry the user-assigned identity.
    app_inputs = _Mocks.inputs[("azure-native:app:ContainerApp", "sipp-dashboard")]
    assert app_inputs["identity"]["type"] == "UserAssigned"
    assert app_inputs["identity"]["userAssignedIdentities"]
    app_env = {e.get("name") for e in app_inputs["template"]["containers"][0].get("env", [])}
    assert "CLOUD_PLATFORM" in app_env
    assert "CLOUD_RUN" not in app_env  # single runtime flag (PR 6)
    # DefaultAzureCredential needs the UAMI's client id to select it — without
    # AZURE_CLIENT_ID, in-process KV auth (AzureSecretsProvider, mcp_oauth
    # write-back) targets a system-assigned identity that does not exist.
    assert "AZURE_CLIENT_ID" in app_env
    # DASHBOARD_URL on the dashboard itself would be a self-referential cycle.
    assert "DASHBOARD_URL" not in app_env
    job_types = {name for typ, name in _Mocks.seen if typ == "azure-native:app:Job"}
    for jname in job_types:
        assert _Mocks.inputs[("azure-native:app:Job", jname)]["identity"]["type"] == "UserAssigned"

    # Key Vault secrets are created for the full contract.
    secret_names = {name for typ, name in _Mocks.seen if typ == "azure-native:keyvault:Secret"}
    for want in ("secret-db-password", "secret-google-credentials",
                 "secret-gdrive-token", "secret-gemini-api-key",
                 "secret-dashboard-secret-key", "secret-db-readonly-password"):
        assert want in secret_names, f"missing KV secret {want}"

    # ── PR 3: jobs derived from config/office-config.json ───────────────────
    # 21 cloud_run agents + 5 script jobs + 1 db-bootstrap = 27. Every job has
    # the identity, no job sets `command` (defect 3), and agent jobs carry
    # AGENT_MODULE.
    job_inputs = [(name, _Mocks.inputs[("azure-native:app:Job", name)]) for name in job_types]
    assert len(job_inputs) == 27, f"expected 27 jobs (21 agents + 5 script + bootstrap), got {len(job_inputs)}"
    for name, inputs in job_inputs:
        assert inputs["identity"]["type"] == "UserAssigned"
        container = inputs["template"]["containers"][0]
        assert not container.get("command"), f"{name} must not set command (bypasses ENTRYPOINT)"
        env_names = {e.get("name") for e in (container.get("env") or [])}
        if name != "job-sipp-db-bootstrap":
            # Every derived/script job carries the dashboard URL so
            # infra_check's dashboard probe has a real target on Azure.
            assert "DASHBOARD_URL" in env_names, f"{name} missing DASHBOARD_URL"
        if name == "job-sipp-om-manager":
            assert "AGENT_MODULE" in env_names
        if name == "job-sipp-rag-index":
            assert "AGENT_MODULE" not in env_names
            assert container.get("args") == ["python3", "scripts/rag_index.py", "--incremental"]

    # ── PR 4: databases + DDL path ──────────────────────────────────────────
    # Five databases, finance_db included.
    db_inputs = [v for (t, n), v in _Mocks.inputs.items()
                 if t == "azure-native:dbforpostgresql:Database"]
    db_names = {v.get("databaseName") for v in db_inputs}
    assert db_names == {"om_db", "ar_db", "ap_db", "office_manager_db", "finance_db"}
    # pgvector availability via the azure.extensions server parameter.
    cfg_inputs = [v for (t, n), v in _Mocks.inputs.items()
                  if t == "azure-native:dbforpostgresql:Configuration"]
    assert cfg_inputs and cfg_inputs[0].get("configurationName") == "azure.extensions"
    assert cfg_inputs[0].get("value") == "vector"
    # The db-bootstrap job exists: Manual trigger, runs the bootstrap script,
    # carries the DDL-role env.
    bootstrap = _Mocks.inputs[("azure-native:app:Job", "job-sipp-db-bootstrap")]
    assert bootstrap["configuration"]["triggerType"] == "Manual"
    boot_container = bootstrap["template"]["containers"][0]
    assert boot_container["args"] == ["python3", "scripts/azure-db-bootstrap.py"]
    boot_env = {e.get("name") for e in boot_container["env"]}
    # DB_READONLY_PASSWORD: the bootstrap mints sipp_readonly (create_readonly_
    # role.py) — without it the dashboard ships credentials for a role that
    # does not exist on Azure.
    assert {"DB_DDL_USER", "DB_ADMIN_USER", "DB_ADMIN_PASSWORD",
            "DB_READONLY_PASSWORD", "DB_SSLMODE"} <= boot_env
    # sipp_admin is the administrator login (owner decision 3).
    server_inputs = _Mocks.inputs[("azure-native:dbforpostgresql:Server", "sipp-db")]
    assert server_inputs["administratorLogin"] == "sipp_admin"
