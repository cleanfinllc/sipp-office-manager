"""The dashboard SERVICE must carry every secret the JOBS carry.

The dashboard runs agent sub-actions as subprocesses of its own container —
AP Tools → AP Invoices executes `modules/ap-checker/scripts/step4_file.py`
in-process rather than dispatching a Cloud Run job. `cloud-entrypoint.sh`
materialises credential FILES from `SECRET_*` env vars, so a secret the service
does not receive is a file that never exists in the dashboard container.

Found 2026-09-01: the service's env list was hand-written and had drifted from
the jobs' shared `_common_job_secrets` by SEVEN entries —

    SECRET_GMAIL_SA_KEY, SECRET_QBO_CREDS, SECRET_PLAID_CONFIG,
    SECRET_PLAID_TOKENS, SECRET_SUNWEST_CREDS, SECRET_MONITORING_TOKENS,
    SECRET_EIA_API_KEY

so AP Tools failed with `no service-account key found ... place the key at
/app/credentials/sipp-runner-key.json` while the identical agent succeeded as a
scheduled job.

tests/unit/test_entrypoint_provisions_canonical_paths.py could not catch this:
it inspects the JOB secret list only. This is the service half of the same
invariant.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INFRA = ROOT / "infra" / "gcp" / "__main__.py"


def _service_env_block() -> str:
    src = INFRA.read_text()
    start = src.index('gcp.cloudrunv2.Service("sipp-dashboard"')
    return src[start:src.index("pulumi.export(\"dashboardUrl\"", start)]


def test_service_secret_env_is_derived_not_hand_listed():
    """A hand-maintained duplicate of the job list is what drifted.

    The service must splat the shared list rather than re-enumerate it.
    """
    block = _service_env_block()
    assert "_common_job_secrets" in block, (
        "the dashboard service must derive its secret env from "
        "_common_job_secrets; a hand-written subset drifted by seven secrets "
        "and broke AP Tools")
    assert re.search(r"\*\[\s*_sec_env\(", block), (
        "expected the shared list to be splatted into the service env")


def test_no_job_secret_is_missing_from_the_service():
    """Every (env, secret) in _common_job_secrets reaches the service.

    Parsed from the module rather than trusted from the splat, so an
    accidental filter/slice on the comprehension still fails.
    """
    src = INFRA.read_text()
    tree = ast.parse(src)
    listed: dict[str, list[tuple[str, str]]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        name = getattr(node.targets[0], "id", "")
        if name not in ("_integration_job_secrets", "_common_job_secrets"):
            continue
        pairs = []
        for elt in ast.walk(node.value):
            if (isinstance(elt, ast.Tuple) and len(elt.elts) == 2
                    and all(isinstance(e, ast.Constant) for e in elt.elts)):
                pairs.append((elt.elts[0].value, elt.elts[1].value))
        listed[name] = pairs

    common = listed.get("_common_job_secrets", [])
    assert common, "_common_job_secrets not found or not a literal list"

    block = _service_env_block()
    # The splat covers the whole list; a per-entry check would only re-test the
    # splat. Assert instead that nothing filters it down.
    splat = re.search(r"\*\[\s*_sec_env\(_e, _s\)\s+for _e, _s in (\w+)\s*\]", block)
    assert splat, "the service env must splat the full shared list unfiltered"
    assert splat.group(1) == "_common_job_secrets", (
        f"service derives from {splat.group(1)}, not the job list")


def test_service_only_secrets_are_still_present():
    """Deriving from the job list must not drop the dashboard's own keys."""
    block = _service_env_block()
    for env in ("DASHBOARD_SECRET_KEY", "DASHBOARD_API_KEY",
                "DB_READONLY_PASSWORD", "DB_DDL_PASSWORD"):
        assert env in block, f"service lost its own {env}"
