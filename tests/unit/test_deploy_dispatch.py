"""deploy.py cloud dispatch guards (PR 5).

In the spirit of tests/test_deploy_profiles.py: monkeypatch run() and assert
halt/resume/verify/reauth with --cloud aws exit non-zero with the
"not supported for cloud=" message and never invoke gcloud.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("deploy_mod", ROOT / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class _Result:
    returncode = 0
    stdout = ""
    stderr = ""


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def fake_run(cmd, cwd=None, check=True, **kwargs):
        calls.append(list(cmd))
        return _Result()

    monkeypatch.setattr(deploy, "run", fake_run)
    return calls


def test_halt_aws_never_calls_gcloud(recorded, monkeypatch):
    """W12 PR 5: AWS halt sets jobsPaused (never-firing EventBridge crons) +
    pulumi up + scales the dashboard service to 0. Never touches gcloud."""
    monkeypatch.setattr(deploy, "pulumi_output", lambda k, s, c: None)  # no outputs -> scale step skipped
    deploy.action_halt("x", "aws")
    cmdstrings = [" ".join(c) for c in recorded]
    assert any("pulumi config set sipp:jobsPaused true" in s for s in cmdstrings)
    assert any(s.startswith("pulumi up --yes") for s in cmdstrings)
    assert all(not s.startswith("gcloud ") for s in cmdstrings)


def test_resume_aws_never_calls_gcloud(recorded, monkeypatch):
    monkeypatch.setattr(deploy, "pulumi_output", lambda k, s, c: None)
    deploy.action_resume("x", "aws")
    cmdstrings = [" ".join(c) for c in recorded]
    assert any("pulumi config set sipp:jobsPaused false" in s for s in cmdstrings)
    assert any(s.startswith("pulumi up --yes") for s in cmdstrings)
    assert all(not s.startswith("gcloud ") for s in cmdstrings)


def test_verify_aws_fails_hard_without_dashboard(monkeypatch, capsys):
    """W10's persisted-skipCloudRun failure mode: a verify that prints
    'not deployed yet' and exits 0 reads as green in CI. action_verify_aws
    must treat a missing dashboardUrl as a FAILURE."""
    monkeypatch.setattr(deploy, "pulumi_output", lambda k, s, c: None)
    with pytest.raises(SystemExit) as ei:
        deploy.action_verify("x", "aws")
    assert ei.value.code == 1
    assert "VERIFY FAILED" in capsys.readouterr().err


def test_reauth_aws_checks_caller_identity(recorded, monkeypatch):
    def fake_run(cmd, cwd=None, check=True, **kwargs):
        recorded.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout='{"Arn": "arn:aws:iam::123:user/x"}', stderr="")
    monkeypatch.setattr(deploy, "run", fake_run)
    deploy.action_reauth("x", "aws")
    assert any(c[0:4] == ["aws", "sts", "get-caller-identity"] for c in recorded)


def test_verify_never_authenticates_gcp_outside_gcp_branch(recorded):
    # _ensure_gcp_auth() must not run for non-gcp clouds (it was previously
    # called after the azure early-return).
    called = {"n": 0}
    original = deploy._ensure_gcp_auth

    def boom():
        called["n"] += 1
        raise AssertionError("_ensure_gcp_auth must not run for aws")

    import unittest.mock as mock
    with mock.patch.object(deploy, "_ensure_gcp_auth", boom):
        with pytest.raises(SystemExit):
            deploy.action_verify("x", "aws")
    assert called["n"] == 0


def test_halt_azure_never_calls_gcloud(recorded):
    deploy.action_halt("x", "azure")  # no rg output -> ingress step skipped
    cmdstrings = [" ".join(c) for c in recorded]
    assert any("pulumi config set sipp:jobsPaused true" in s for s in cmdstrings)
    # `pulumi up` without --yes prompts for confirmation and hangs any
    # non-interactive run.
    assert any(s.startswith("pulumi up --yes") for s in cmdstrings)
    assert all(not s.startswith("gcloud ") for s in cmdstrings)


def test_resume_azure_never_calls_gcloud(recorded):
    deploy.action_resume("x", "azure")
    cmdstrings = [" ".join(c) for c in recorded]
    assert any("pulumi config set sipp:jobsPaused false" in s for s in cmdstrings)
    assert any(s.startswith("pulumi up --yes") for s in cmdstrings)
    assert all(not s.startswith("gcloud ") for s in cmdstrings)


@pytest.fixture
def bootstrap_poll(monkeypatch):
    """Fake the execution poll; returns a dict to set the terminal status."""
    state = {"status": "Succeeded", "polls": []}

    def fake_subprocess_run(cmd, **kwargs):
        state["polls"].append(list(cmd))
        return SimpleNamespace(returncode=0, stdout=f"{state['status']}\n", stderr="")

    monkeypatch.setattr(deploy.subprocess, "run", fake_subprocess_run)
    return state


def _bootstrap_start_run(recorded):
    def fake_run(cmd, cwd=None, check=True, **kwargs):
        recorded.append(list(cmd))
        if cmd[:4] == ["az", "containerapp", "job", "start"]:
            return SimpleNamespace(returncode=0, stdout="sipp-db-bootstrap-abc123\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return fake_run


def test_migrate_azure_runs_bootstrap_and_waits(monkeypatch, recorded, bootstrap_poll):
    monkeypatch.setattr(deploy, "pulumi_output", lambda k, s, c: "my-rg")
    monkeypatch.setattr(deploy, "run", _bootstrap_start_run(recorded))
    deploy.action_migrate("x", "azure", fatal=True)
    start = [c for c in recorded if c[:4] == ["az", "containerapp", "job", "start"]]
    assert start and "sipp-db-bootstrap" in start[0]
    # The outcome was actually checked — `job start` exiting 0 only means an
    # execution was created, and reporting that as success let a failed
    # migration chain masquerade as a completed deploy.
    assert bootstrap_poll["polls"], "execution status was never polled"
    assert "--job-execution-name" in bootstrap_poll["polls"][0]
    assert "sipp-db-bootstrap-abc123" in bootstrap_poll["polls"][0]


def test_grants_azure_bootstrap_failure_is_fatal(monkeypatch, recorded, bootstrap_poll):
    bootstrap_poll["status"] = "Failed"
    monkeypatch.setattr(deploy, "pulumi_output", lambda k, s, c: "my-rg")
    monkeypatch.setattr(deploy, "run", _bootstrap_start_run(recorded))
    with pytest.raises(SystemExit) as ei:
        deploy.action_grants("x", "azure", fatal=True)
    assert ei.value.code == 1


def test_grants_azure_bootstrap_failure_nonfatal_returns(monkeypatch, recorded, bootstrap_poll):
    bootstrap_poll["status"] = "Failed"
    monkeypatch.setattr(deploy, "pulumi_output", lambda k, s, c: "my-rg")
    monkeypatch.setattr(deploy, "run", _bootstrap_start_run(recorded))
    deploy.action_grants("x", "azure", fatal=False)  # must not raise


def test_acr_image_digest_parses_sha256(monkeypatch):
    monkeypatch.setattr(
        deploy, "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="sha256:abc123\n", stderr=""),
    )
    assert deploy._acr_image_digest("acr.azurecr.io", "dashboard") == "sha256:abc123"


def test_pin_image_digests_azure_sets_config(monkeypatch, recorded):
    monkeypatch.setattr(deploy, "pulumi_output", lambda k, s, c: "acr.azurecr.io")

    def fake_run(cmd, cwd=None, check=True, **kwargs):
        recorded.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="sha256:deadbeef\n", stderr="")

    monkeypatch.setattr(deploy, "run", fake_run)
    deploy.pin_image_digests("x", "azure")
    cmdstrings = [" ".join(c) for c in recorded]
    assert any("az acr manifest show-metadata" in s for s in cmdstrings)
    assert ["pulumi", "config", "set", "sipp:dashboardImageDigest", "sha256:deadbeef",
            "--stack", "x"] in recorded
    assert all(not s.startswith("gcloud ") for s in cmdstrings)


def test_secrets_azure_defaults_db_postgres_password_from_pulumi_config(monkeypatch, tmp_path):
    """db-postgres-password IS the Flexible Server admin password (pulumi
    sipp:dbPassword). When the operator has not exported DB_POSTGRES_PASSWORD,
    action_secrets_azure must default it from the stack config — two hand-kept
    copies of the same password WILL drift, and the drift surfaces as the
    bootstrap job failing auth as sipp_admin."""
    kv_sets = []

    def fake_run(cmd, cwd=None, check=True, **kwargs):
        if cmd[:3] == ["pulumi", "config", "get"]:
            # `pulumi config get` prints a secret's plaintext with NO flag;
            # --show-secrets is rejected ("unknown flag") and the fallback
            # silently skipped — this fake originally ASSERTED the wrong flag,
            # faithfully reproducing the bug (fake written to match the code).
            assert "--show-secrets" not in cmd, "pulumi config get rejects --show-secrets"
            assert "sipp:dbPassword" in cmd
            return SimpleNamespace(returncode=0, stdout="the-admin-pw\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_subprocess_run(cmd, **kwargs):
        if cmd[:4] == ["az", "keyvault", "secret", "set"]:
            kv_sets.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(deploy, "run", fake_run)
    monkeypatch.setattr(deploy.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(deploy, "pulumi_output", lambda k, s, c: "my-kv")
    monkeypatch.setattr(deploy, "_read_env_local", lambda: {})
    for var in deploy._AZURE_VALUE_SECRETS:
        monkeypatch.delenv(var, raising=False)

    deploy.action_secrets_azure("x")

    by_name = {c[c.index("--name") + 1]: c for c in kv_sets}
    assert "db-postgres-password" in by_name, "admin password not defaulted from pulumi config"
    cmd = by_name["db-postgres-password"]
    assert cmd[cmd.index("--value") + 1] == "the-admin-pw"
    # The other value-secrets stay skipped when their env vars are absent.
    assert "gemini-api-key" not in by_name


def test_azure_build_has_no_writeonly_config_upload():
    """cloud-entrypoint.sh downloads config only for GCS_BUCKET, so an Azure
    blob upload of config files is write-only: it printed OK per file and
    nothing ever read the blobs. Azure containers use the baked-in config."""
    src = (ROOT / "deploy.py").read_text(encoding="utf-8")
    assert '"az", "storage", "blob", "upload"' not in src.replace("'", '"')


def test_action_up_resets_persisted_skip_cloud_run(monkeypatch, recorded):
    """`pulumi up --config sipp:skipCloudRun=true` (phase 1) PERSISTS the value
    into the stack config, so the phase-4 up silently provisioned nothing
    ("unchanged") and the deploy exited green with no dashboard. The non-skip
    up must reset the flag first."""
    monkeypatch.setattr(deploy, "pin_image_digests", lambda s, c: None)
    monkeypatch.setattr(deploy, "action_grants", lambda s, c, fatal=True: None)
    monkeypatch.setattr(deploy, "action_migrate", lambda s, c, fatal=False: None)
    # The live-stack delete guard is pinned by test_pulumi_up_delete_guard.py;
    # this test targets the config-reset ordering, so stub it out.
    monkeypatch.setattr(deploy, "_refuse_if_preview_deletes",
                        lambda s, c, allow_deletes=False: None)
    deploy.action_up("x", "azure", skip_cloud_run=False)
    reset = recorded.index(["pulumi", "config", "set", "sipp:skipCloudRun", "false", "--stack", "x"])
    up = recorded.index(["pulumi", "up", "--yes", "--stack", "x"])
    assert reset < up, "skipCloudRun must be reset BEFORE the full pulumi up"


def test_action_up_skip_phase_does_not_reset(monkeypatch, recorded):
    monkeypatch.setattr(deploy, "pin_image_digests", lambda s, c: None)
    deploy.action_up("x", "azure", skip_cloud_run=True)
    assert ["pulumi", "config", "set", "sipp:skipCloudRun", "false", "--stack", "x"] not in recorded
    assert ["pulumi", "up", "--yes", "--config", "sipp:skipCloudRun=true", "--stack", "x"] in recorded


def test_az_secret_set_never_prints_secret_values():
    """az keyvault secret set prints the created secret INCLUDING ITS VALUE as
    JSON by default — every call site must pass --output none or the deploy
    log collects every credential file."""
    src = (ROOT / "deploy.py").read_text(encoding="utf-8")
    import re
    for m in re.finditer(r'"az", "keyvault", "secret", "set"[^\]]*\]', src, re.DOTALL):
        assert '"--output", "none"' in m.group(0), m.group(0)[:120]
