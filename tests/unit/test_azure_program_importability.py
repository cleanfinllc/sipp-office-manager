"""Guards that the Azure Pulumi program is importable and wired correctly.

Static (ast/source-level) guards so CI can run them without the large
``pulumi-azure-native`` wheel. Every guard was shown to FAIL on the pre-fix
source (commit 13718af, PR 1 base): the pre-fix program had ``secret_value=``
on ``EnvironmentVarArgs`` (an invalid kwarg), ``FlexibleServer`` (a class that
does not exist in v3), ``cfg.require("subscriptionId")`` (hard-fails before
reaching Azure), a ``POSTGRES_*`` env contract read by nothing, and a
``Pulumi.yaml`` top-level ``config:`` schema block Pulumi could not load.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AZURE_PROGRAM = ROOT / "infra" / "azure" / "__main__.py"
AZURE_REQS = ROOT / "infra" / "azure" / "requirements.txt"
AZURE_YAML = ROOT / "infra" / "azure" / "Pulumi.yaml"


def _tree() -> ast.Module:
    return ast.parse(AZURE_PROGRAM.read_text(encoding="utf-8"))

def _dotted(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _calls_named(tree: ast.Module, name: str) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _dotted(n.func) == name]




def test_azure_program_parses():
    _tree()


def test_no_secret_value_kwarg():
    # EnvironmentVarArgs accepts exactly name/secret_ref/value.
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "EnvironmentVarArgs":
            assert not any(kw.arg == "secret_value" for kw in node.keywords if kw.arg)


def test_dbforpostgresql_server_not_flexible():
    flexible = server = False
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute)                 and node.value.attr == "dbforpostgresql":
            flexible |= node.attr == "FlexibleServer"
            server |= node.attr == "Server"
    assert not flexible
    assert server


def test_dbforpostgresql_enums_use_v3_names():
    # v3 renamed the enum classes; the v2 names raise AttributeError at import
    # (module-level lookups — the mock test caught these after the two headline
    # renames, which only covered *Args kwargs).
    old_names = {"ServerVersion", "GeoRedundantBackupEnum", "HighAvailabilityMode"}
    attrs = {node.attr for node in ast.walk(_tree())
             if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute)
             and node.value.attr == "dbforpostgresql"}
    assert not old_names & attrs
    assert "PostgresMajorVersion" in attrs
    assert "PostgreSqlFlexibleServerHighAvailabilityMode" in attrs



def test_kv_secrets_carry_ignore_changes():
    # Load-bearing guard (PR 2): without ignore_changes=["properties.value"],
    # the second `pulumi up` after `--action secrets` resets every real
    # credential back to the seed placeholder. No mocked test catches it.
    secrets = _calls_named(_tree(), "azure.keyvault.Secret")
    assert secrets, "no azure.keyvault.Secret resources"
    for call in secrets:
        opts = next((kw.value for kw in call.keywords if kw.arg == "opts"), None)
        assert opts is not None and _dotted(opts.func) == "pulumi.ResourceOptions", \
            "keyvault.Secret without pulumi.ResourceOptions"
        ignore = next((kw.value for kw in opts.keywords if kw.arg == "ignore_changes"), None)
        assert ignore is not None, "keyvault.Secret without ignore_changes"
        items = [e.value for e in ignore.elts] if isinstance(ignore, (ast.List, ast.Tuple)) else []
        assert "properties.value" in items, "ignore_changes must cover properties.value"


def test_kv_vault_has_two_access_policies():
    vaults = _calls_named(_tree(), "azure.keyvault.Vault")
    assert len(vaults) == 1
    props = next((kw.value for kw in vaults[0].keywords if kw.arg == "properties"), None)
    policies = _calls_named(props, "azure.keyvault.AccessPolicyEntryArgs") if props else []
    assert len(policies) == 2, "KV must have identity-read AND deployer-write policies"


def test_identity_attached_to_app_and_jobs():
    tree = _tree()
    for res in ("azure.app.ContainerApp", "azure.app.Job"):
        calls = _calls_named(tree, res)
        assert calls, f"no {res} calls"
        for call in calls:
            assert any(kw.arg == "identity" for kw in call.keywords), f"{res} missing identity"
    identities = _calls_named(tree, "azure.app.ManagedServiceIdentityArgs")
    assert identities, "no ManagedServiceIdentityArgs"
    for call in identities:
        typ = next((kw.value for kw in call.keywords if kw.arg == "type"), None)
        assert isinstance(typ, ast.Attribute) and typ.attr == "USER_ASSIGNED"



def test_no_cfg_require_subscription_id():
    tree = _tree()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)                 and node.func.attr == "require" and isinstance(node.func.value, ast.Name)                 and node.func.value.id == "cfg":
            args = [a.value for a in node.args if isinstance(a, ast.Constant)]
            assert "subscriptionId" not in args
    assert any(getattr(n.func, "attr", None) == "get_client_config" for n in ast.walk(tree)
               if isinstance(n, ast.Call))


def test_azure_name_helper_wired():
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Name) and func.id == "azure_name") or \
               (isinstance(func, ast.Attribute) and func.attr == "azure_name"):
                return
    raise AssertionError("no azure_name(...) call found in infra/azure/__main__.py")


def test_runtime_env_uses_db_contract():
    names = []
    for node in ast.walk(_tree()):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "EnvironmentVarArgs":
            for kw in node.keywords:
                if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                    names.append(str(kw.value.value))
    assert "DB_HOST" in names
    assert not any(n.startswith("POSTGRES_") for n in names)
    # DB_PASSWORD now arrives through the secret-backed contract (secret_ref
    # "db-password" listed in _COMMON_JOB_SECRETS, mirrored from GCP).
    src = AZURE_PROGRAM.read_text(encoding="utf-8")
    assert re.search(r'\("DB_PASSWORD",\s+"db-password"\)', src)


def test_jobs_use_agent_module_not_command():
    # Defect 3: `command=` bypasses the Dockerfile ENTRYPOINT
    # (scripts/cloud-entrypoint.sh), so no credential file ever lands. Agent
    # jobs must run through AGENT_MODULE; script jobs use `args` (entrypoint
    # execs "$@" when AGENT_MODULE is unset).
    tree = _tree()
    jobs = _calls_named(tree, "azure.app.Job")
    assert jobs, "no azure.app.Job calls"
    for call in jobs:
        assert not any(kw.arg == "command" for kw in call.keywords), "Job must not set command"
    # AGENT_MODULE env exists for the agent path.
    assert "AGENT_MODULE" in AZURE_PROGRAM.read_text(encoding="utf-8")



def test_finance_db_present():
    # The databases are created in a for-loop over a list literal.
    tree = _tree()
    for node in ast.walk(tree):
        if isinstance(node, ast.For) and isinstance(node.iter, ast.List):
            items = [e.value for e in node.iter.elts if isinstance(e, ast.Constant)]
            if "office_manager_db" in items:
                assert "finance_db" in items, "finance_db missing from the DB list"
                return
    raise AssertionError("no database creation loop found")


def test_sipp_admin_is_administrator_login():
    server = _calls_named(_tree(), "azure.dbforpostgresql.Server")[0]
    login = next((kw.value for kw in server.keywords if kw.arg == "administrator_login"), None)
    assert login is not None
    # db_admin_user (config, default sipp_admin) — never the literal sipp_app.
    assert not (isinstance(login, ast.Constant) and login.value == "sipp_app")


def test_pgvector_configuration_present():
    tree = _tree()
    cfgs = _calls_named(tree, "azure.dbforpostgresql.Configuration")
    assert cfgs, "no server Configuration resources"
    names = [next((kw.value.value for kw in c.keywords
                   if kw.arg == "configuration_name" and isinstance(kw.value, ast.Constant)), None)
             for c in cfgs]
    assert "azure.extensions" in names


def test_azure_env_uses_cloud_platform_not_cloud_run():
    # Single runtime flag (PR 6): CLOUD_RUN made ops.py route every "Run
    # agent" button into google.auth.default() (500 on Azure).
    src = AZURE_PROGRAM.read_text(encoding="utf-8")
    assert 'name="CLOUD_PLATFORM"' in src
    assert 'name="CLOUD_RUN"' not in src



def test_requirements_pinned():
    # An unpinned major lets a renamed resource break the program silently.
    reqs = AZURE_REQS.read_text(encoding="utf-8")
    assert re.search(r"pulumi-azure-native==[\d.]+", reqs), reqs
    assert "pulumi-azure-native>=" not in reqs


def test_pulumi_yaml_loadable_shape():
    # A top-level `config:` schema block is only valid in Pulumi.template.yaml;
    # declaring one in Pulumi.yaml made `pulumi` unable to load the project.
    yaml_text = AZURE_YAML.read_text(encoding="utf-8")
    assert not re.search(r"^config:\s*$", yaml_text, re.M)
    assert "subscriptionId" not in yaml_text


def test_program_reads_skip_cloud_run():
    """deploy.py --action all phase 1 sets sipp:skipCloudRun=true; a program
    that never reads it creates the ContainerApp + 27 Jobs against an empty
    ACR and the first `pulumi up` of a fresh tenant fails at image validation."""
    src = AZURE_PROGRAM.read_text(encoding="utf-8")
    assert 'cfg.get_bool("skipCloudRun")' in src
    assert "if skip_cloud_run" in src or "if not skip_cloud_run" in src


def test_runtime_image_installs_azure_sdk():
    """azure-identity + azure-keyvault-secrets must be in the ROOT
    requirements.txt (the one the Dockerfile installs). infra/azure/
    requirements.txt is deployer-side only — with the SDK missing from the
    image, AzureSecretsProvider raises ImportError inside every Azure
    container and the mcp_oauth Key Vault write-back silently drops every
    refreshed token."""
    reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    lines = [ln.split("#")[0].strip() for ln in reqs.splitlines()]
    assert any(ln.startswith("azure-identity") for ln in lines)
    assert any(ln.startswith("azure-keyvault-secrets") for ln in lines)


def test_common_env_selects_the_uami():
    """AZURE_CLIENT_ID must be in the common env: DefaultAzureCredential does
    not find a user-assigned identity on its own — without the client id it
    requests a token for the (non-existent) system-assigned identity."""
    src = AZURE_PROGRAM.read_text(encoding="utf-8")
    assert '"AZURE_CLIENT_ID"' in src
    assert "identity.client_id" in src


def test_no_dead_config_reads():
    """gdriveFolderName was read and used by nothing — a config key the
    runtime ignores invites an operator to set it and expect an effect."""
    src = AZURE_PROGRAM.read_text(encoding="utf-8")
    assert "gdriveFolderName" not in src


def test_uami_map_form_everywhere():
    """Every identity attachment uses the ARM map form ({id: {}}); the SDK's
    array form is rejected by the Jobs API and breaks output translation on
    the ContainerApp (which is what the jobs' DASHBOARD_URL env reads)."""
    src = AZURE_PROGRAM.read_text(encoding="utf-8")
    assert "user_assigned_identities=[identity.id]" not in src
    assert "user_assigned_identities=_uami_identity_map" in src
