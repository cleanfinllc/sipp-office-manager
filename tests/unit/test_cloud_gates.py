"""Live suites for a cloud this tenant does not deploy on skip; its own cloud runs.

The tenant's cloud is wherever its Pulumi stack config lives
(`infra/<cloud>/Pulumi.<stack>.yaml`), and that answer does not depend on
`SIPP_TEST_TARGET`: the local stack is the DR/dev copy of the same deployment.
Until 2026-11-30 the cross-cloud gate answered only under the cloud target, so a
plain run had none. The Graph suites hit a torn-down Azure tenant (27 failures),
and the GCP Cloud Run suite skipped on the pre-cutover premise that "profile
local" meant there was no Cloud Run deployment at all.

These use synthetic stack files in a temp tree, so they hold on any tenant.
"""
from __future__ import annotations

import pytest

from tests import capabilities as caps
import tests.target as target


def _clear():
    caps.deployed_cloud_provider.cache_clear()
    caps.cloud_dashboard_reason.cache_clear()
    caps.graph_reason.cache_clear()


@pytest.fixture
def stack(tmp_path, monkeypatch):
    """Point the gates at a temp repo with stack `t1`; return a placer."""
    monkeypatch.setattr(caps, "ROOT", tmp_path)
    monkeypatch.setattr(target, "CLOUD_STACK", "t1")
    monkeypatch.delenv("DEPLOY_PROFILE", raising=False)
    _clear()

    def place(*clouds):
        for cloud in clouds:
            d = tmp_path / "infra" / cloud
            d.mkdir(parents=True, exist_ok=True)
            (d / "Pulumi.t1.yaml").write_text("config: {}\n")
        _clear()
    yield place
    _clear()


@pytest.mark.parametrize("test_target", ["local", "cloud"])
def test_deployed_cloud_does_not_depend_on_the_test_target(stack, monkeypatch, test_target):
    stack("gcp")
    monkeypatch.setattr(target, "current_target", lambda: test_target)
    assert caps.deployed_cloud_provider() == "gcp"


def test_other_clouds_skip_and_the_deployed_one_does_not(stack):
    stack("gcp")
    assert "'gcp', not 'azure'" in caps.cross_cloud_reason("azure")
    assert "'gcp', not 'aws'" in caps.cross_cloud_reason("aws")
    assert caps.cross_cloud_reason("gcp") == ""


def test_graph_suites_skip_on_a_gcp_tenant_even_with_azure_credentials(stack, monkeypatch):
    stack("gcp")
    for k in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET"):
        monkeypatch.setenv(k, "present")
    assert "not 'azure'" in caps.graph_reason()


def test_an_azure_tenant_still_runs_its_graph_suites(stack, monkeypatch):
    stack("azure")
    for k in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET"):
        monkeypatch.setenv(k, "present")
    assert "not 'azure'" not in caps.graph_reason()


@pytest.mark.parametrize("found", [(), ("gcp", "aws")])
def test_an_undetermined_cloud_gates_nothing(stack, found):
    stack(*found)
    assert caps.deployed_cloud_provider() == ""
    assert caps.cross_cloud_reason("azure") == ""


def test_the_gcp_suite_runs_on_a_gcp_tenant_from_a_local_shell(stack, monkeypatch):
    stack("gcp")
    monkeypatch.setattr(target, "current_target", lambda: "local")
    monkeypatch.setattr(caps, "gcloud_reason", lambda: "")
    assert caps.cloud_dashboard_reason() == ""


def test_the_gcp_suite_names_a_missing_gcloud_login(stack, monkeypatch):
    stack("gcp")
    monkeypatch.setattr(target, "current_target", lambda: "local")
    monkeypatch.setattr(caps, "gcloud_reason", lambda: "gcloud has no active account")
    assert caps.cloud_dashboard_reason() == "gcloud has no active account"


@pytest.mark.parametrize("cloud", ["aws", "azure"])
def test_the_gcp_suite_skips_on_another_cloud(stack, monkeypatch, cloud):
    stack(cloud)
    monkeypatch.setattr(target, "current_target", lambda: "local")
    monkeypatch.setattr(caps, "gcloud_reason", lambda: "")
    assert f"runs on '{cloud}'" in caps.cloud_dashboard_reason()
