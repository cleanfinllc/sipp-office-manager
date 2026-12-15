"""deploy.py secret-map unification guard (PR 2)."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy.py"


def _tree() -> ast.Module:
    return ast.parse(DEPLOY.read_text(encoding="utf-8"))


def _assign_dict_value(tree: ast.Module, name: str) -> ast.Dict | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name \
                and isinstance(node.value, ast.Dict):
            return node.value
    return None


def test_deploy_secret_file_map_is_unified():
    # GCP and Azure must share ONE file->secret map. The drift left
    # google-credentials/plaid-tokens/sunwest-creds out of the Azure map —
    # without google-credentials no Gmail agent can authenticate on Azure.
    d = _assign_dict_value(_tree(), "_SECRET_FILE_MAP")
    assert d is not None, "no _SECRET_FILE_MAP constant in deploy.py"
    values = {v.value for v in d.values}
    assert {"google-credentials", "plaid-tokens", "sunwest-creds"} <= values


def test_deploy_secret_maps_are_module_level():
    # No per-cloud inline dicts allowed — they drift (see above).
    assert _assign_dict_value(_tree(), "_ENV_SECRET_MAP") is not None
    assert _assign_dict_value(_tree(), "_AZURE_VALUE_SECRETS") is not None


def test_aws_value_secrets_match_azure():
    """W12 PR 1 unified the secret-name set across all three clouds. AWS must
    use the SAME value-secret map as Azure — a drift here leaves the AWS
    containers reading placeholders for gemini-api-key/db-readonly-password/
    sunwest-master-pwd/plaid-config."""
    src = DEPLOY.read_text(encoding="utf-8")
    assert "_AWS_VALUE_SECRETS = _AZURE_VALUE_SECRETS" in src


def test_aws_build_has_no_writeonly_config_upload():
    """Defect 7: cloud-entrypoint.sh downloads config only for GCS_BUCKET, so
    an AWS S3 config upload is write-only — it prints OK per file and nothing
    ever reads the blobs. Deleted, matching the Azure leg."""
    src = DEPLOY.read_text(encoding="utf-8")
    assert '"aws", "s3", "cp"' not in src.replace("'", '"')
