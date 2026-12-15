"""IAP allow-list comes from stack config, and a deploy can always apply it.

2026-12-11: the first `sipp:iapMembers` entry failed `pulumi up` with
`403 iap.webServices.getIamPolicy` because the deploying service account held
roles/editor, which does not include it. The program now grants the deploying
identity roles/iap.admin itself, and every IAP grant waits for that.
These are source-level checks: the program needs a live Pulumi engine to run.
"""
from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INFRA = ROOT / "infra" / "gcp" / "__main__.py"
SETUP = ROOT / "scripts" / "gcp-setup.py"


def _src() -> str:
    return INFRA.read_text()


def test_iap_members_are_read_from_stack_config():
    assert 'cfg.get_object("iapMembers")' in _src()


def test_deploying_identity_is_granted_iap_admin_and_kept():
    src = _src()
    assert "get_client_open_id_user_info()" in src
    m = re.search(r"gcp\.projects\.IAMMember\(\s*\"deployer-iap-admin-\"(.*?)\n    \)", src, re.S)
    assert m, "no project IAM grant for the deploying identity"
    body = m.group(1)
    assert 'role="roles/iap.admin"' in body
    assert "retain_on_delete=True" in body


def test_every_iap_grant_waits_for_the_admin_grant():
    """A grant created before the role exists repeats the 403."""
    tree = ast.parse(_src())
    calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "WebBackendServiceIamMember"
    ]
    assert len(calls) >= 3  # admin, runner, the iapMembers loop
    for c in calls:
        opts = [k for k in c.keywords if k.arg == "opts"]
        assert opts and isinstance(opts[0].value, ast.Name) \
            and opts[0].value.id == "_iap_opts", ast.unparse(c)[:120]


def _setup_module():
    spec = importlib.util.spec_from_file_location("gcp_setup", SETUP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_setup_grants_the_deployer_iap_admin():
    assert "roles/iap.admin" in _setup_module().DEPLOYER_ROLES


def test_setup_names_a_service_account_as_one():
    mod = _setup_module()
    assert mod._iam_member("deployer@proj.iam.gserviceaccount.com") == \
        "serviceAccount:deployer@proj.iam.gserviceaccount.com"
    assert mod._iam_member("ops@example.com") == "user:ops@example.com"
