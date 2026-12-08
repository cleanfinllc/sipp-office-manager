"""A deployment names its Pulumi state backend; it never inherits the machine's
global `pulumi login`.

Incident 2026-10-26: another project's `pulumi login gs://<its-bucket>` re-pointed
~/.pulumi at that bucket, and every sipp `deploy.py --action up` then failed with
a 403 on a bucket it has no business reading. Values derive from the resolved
tenant config rather than restating the bucket name.
"""
from pathlib import Path

from core import pulumi_backend as pb
from core.config_loader import get_config

ROOT = Path(__file__).resolve().parents[2]


def test_gcp_backend_is_derived_from_the_tenant_project():
    project = get_config("tenant").get("gcp_project_id", "")
    expected = get_config("tenant").get("pulumi_backend_url") or (
        f"gs://{pb.STATE_BUCKET_PREFIX}{project}" if project else None)
    assert pb.backend_url("gcp", {}) == expected


def test_explicit_env_wins_over_derivation():
    assert pb.backend_url("gcp", {"PULUMI_BACKEND_URL": "gs://elsewhere"}) == "gs://elsewhere"


def test_other_clouds_keep_their_default():
    assert pb.backend_url("aws", {}) is None
    assert pb.backend_url("azure", {}) is None


def test_pin_exports_the_value_for_child_processes():
    env: dict = {}
    url = pb.pin_backend("gcp", env)
    assert env.get("PULUMI_BACKEND_URL") == url


def test_pin_leaves_env_alone_when_nothing_resolves():
    env: dict = {}
    assert pb.pin_backend("aws", env) is None
    assert "PULUMI_BACKEND_URL" not in env


def test_backend_never_points_at_another_projects_bucket():
    url = pb.backend_url("gcp", {}) or ""
    project = get_config("tenant").get("gcp_project_id", "")
    assert not project or project in url


def test_deploy_py_pins_before_dispatching_any_action():
    src = (ROOT / "deploy.py").read_text()
    assert "pin_backend(args.cloud)" in src
    assert src.index("pin_backend(args.cloud)") < src.index("dispatch = {")


def test_cloud_deploy_wrapper_pins_the_same_backend():
    sh = (ROOT / "scripts" / "cloud-deploy.sh").read_text()
    assert "core.pulumi_backend" in sh and "PULUMI_BACKEND_URL" in sh
    assert sh.index("core.pulumi_backend") < sh.index('"$PULUMI" preview')
