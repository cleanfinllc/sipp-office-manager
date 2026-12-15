"""Pins core/qbo_creds.py — the QBO credential write-back and its gate.

The QBO chain died between 2026-08-17 and 2026-08-21 because fetch-qbo-costs.py
refreshed the (rotating) Intuit token inside a Cloud Run job and saved it only
to the container's ephemeral filesystem: the rotation died with the container,
the qbo-creds secret went stale, and every later run — cloud and local —
answered ``invalid_grant`` until an interactive re-auth. 2-scan-qbo.py had a
private write-back, gated on CLOUD_RUN=1, which the compose entrypoint exports
in LOCAL containers too (the same trap test_monitoring_token_store pins for
monitoring tokens).

These tests pin:
  * the gate — CLOUD_RUN_JOB / K_SERVICE fire the write-back, the compose
    entrypoint's CLOUD_RUN=1 does not;
  * the payload — what lands in Secret Manager is byte-identical to the file;
  * failure isolation — a write-back error warns, never kills the run;
  * project-id resolution — PROJECT_ID env, then tenant.json, never a
    placeholder;
  * one definition — every QBO script persists via core.qbo_creds.save_creds.
"""

import json
import sys
import types
from pathlib import Path

import pytest

from core import qbo_creds

REPO_ROOT = Path(__file__).resolve().parents[2]

QBO_SCRIPTS = (
    REPO_ROOT / "modules" / "om-manager" / "scripts" / "fetch-qbo-costs.py",
    REPO_ROOT / "modules" / "ar-checker" / "scripts" / "2-scan-qbo.py",
    REPO_ROOT / "modules" / "ar-checker" / "scripts" / "setup-qbo-auth.py",
    # Debug tool refreshes the QBO token; its write-back must use the same
    # save_creds/Secret-Manager path or an operator run rotates the token and
    # the cloud secret keeps the consumed one (invalid_grant next run).
    REPO_ROOT / "modules" / "ar-checker" / "scripts" / "debug-qbo-dates.py",
    # infra_check refreshes the QBO token on every run; its write-back must
    # ride the same save_creds/Secret-Manager path or each rotation dies with
    # the container and strands later runs on invalid_grant.
    REPO_ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py",
)

CREDS = {
    "client_id": "cid",
    "client_secret": "sec",
    "realm_id": "123",
    "refresh_token": "rt",
    "access_token": "at",
}

_RUNTIME_VARS = (
    "K_SERVICE",
    "CLOUD_RUN_JOB",
    "ECS_CONTAINER_METADATA_URI_V4",
    "AWS_EXECUTION_ENV",
    "CLOUD_PLATFORM",
    "CLOUD_RUN",
    "PROJECT_ID",
)


@pytest.fixture(autouse=True)
def _bare_env(monkeypatch):
    for var in _RUNTIME_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def fake_secretmanager(monkeypatch):
    """Install a fake google.cloud.secretmanager; returns the recorded calls."""
    calls = []

    class _Client:
        def add_secret_version(self, request):
            calls.append(request)

    sm = types.ModuleType("google.cloud.secretmanager")
    sm.SecretManagerServiceClient = _Client
    cloud = types.ModuleType("google.cloud")
    cloud.secretmanager = sm
    google = types.ModuleType("google")
    google.cloud = cloud
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.secretmanager", sm)
    return calls


def test_cloud_run_job_fires_the_write_back(tmp_path, monkeypatch, fake_secretmanager):
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    monkeypatch.setenv("PROJECT_ID", "test-proj")
    path = tmp_path / "qbo-creds.json"

    qbo_creds.save_creds(CREDS, path)

    assert len(fake_secretmanager) == 1
    req = fake_secretmanager[0]
    assert req["parent"] == "projects/test-proj/secrets/qbo-creds"
    # The secret must be byte-identical to the canonical file, or the next
    # container starts from a token the file no longer holds.
    assert req["payload"]["data"] == path.read_bytes()


def test_k_service_fires_the_write_back(tmp_path, monkeypatch, fake_secretmanager):
    monkeypatch.setenv("K_SERVICE", "sipp-dashboard")
    monkeypatch.setenv("PROJECT_ID", "test-proj")

    qbo_creds.save_creds(CREDS, tmp_path / "qbo-creds.json")

    assert len(fake_secretmanager) == 1


def test_compose_entrypoint_flag_does_not_count_as_cloud(
    tmp_path, monkeypatch, fake_secretmanager
):
    """CLOUD_RUN=1 is exported unconditionally by cloud-entrypoint.sh, in local
    compose containers too — trusting it pushes dev rotations into the
    tenant's Secret Manager (and was 2-scan-qbo.py's original gate)."""
    monkeypatch.setenv("CLOUD_RUN", "1")
    monkeypatch.setenv("PROJECT_ID", "test-proj")
    path = tmp_path / "qbo-creds.json"

    qbo_creds.save_creds(CREDS, path)

    assert fake_secretmanager == []
    assert json.loads(path.read_text()) == CREDS  # file still written


def test_bare_env_writes_the_file_only(tmp_path, fake_secretmanager):
    path = tmp_path / "qbo-creds.json"

    qbo_creds.save_creds(CREDS, path)

    assert fake_secretmanager == []
    assert json.loads(path.read_text()) == CREDS


def test_write_back_failure_does_not_kill_the_run(tmp_path, monkeypatch, capsys):
    """The refresh already succeeded; losing the write-back is a warning for
    the NEXT run, not a failure of this one."""
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    monkeypatch.setenv("PROJECT_ID", "test-proj")

    class _Client:
        def add_secret_version(self, request):
            raise RuntimeError("secret manager down")

    sm = types.ModuleType("google.cloud.secretmanager")
    sm.SecretManagerServiceClient = _Client
    cloud = types.ModuleType("google.cloud")
    cloud.secretmanager = sm
    google = types.ModuleType("google")
    google.cloud = cloud
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.secretmanager", sm)

    path = tmp_path / "qbo-creds.json"
    qbo_creds.save_creds(CREDS, path)  # must not raise

    assert json.loads(path.read_text()) == CREDS
    assert "WARNING" in capsys.readouterr().out


def test_project_id_falls_back_to_tenant_config(
    tmp_path, monkeypatch, fake_secretmanager
):
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    import core.config_loader as config_loader

    monkeypatch.setattr(
        config_loader, "get_config", lambda name: {"gcp_project_id": "tenant-proj"}
    )

    qbo_creds.save_creds(CREDS, tmp_path / "qbo-creds.json")

    assert fake_secretmanager[0]["parent"] == "projects/tenant-proj/secrets/qbo-creds"


def test_placeholder_project_id_skips_the_write_back(
    tmp_path, monkeypatch, fake_secretmanager, capsys
):
    """The private copy this replaced defaulted to 'your-gcp-project-id' —
    addressing a project that does not exist reads as working wiring."""
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    import core.config_loader as config_loader

    monkeypatch.setattr(
        config_loader, "get_config", lambda name: {"gcp_project_id": "CHANGE_ME"}
    )

    qbo_creds.save_creds(CREDS, tmp_path / "qbo-creds.json")

    assert fake_secretmanager == []
    assert "WARNING" in capsys.readouterr().out


def test_every_qbo_script_persists_via_the_core_helper():
    """One definition: scripts import save_creds and carry no private
    Secret Manager write-back (the two copies had already diverged — one had
    the write-back, one had none, and the gate on the copy that had it was
    wrong)."""
    for script in QBO_SCRIPTS:
        text = script.read_text(encoding="utf-8")
        assert "from core.qbo_creds import save_creds" in text, script.name
        assert "add_secret_version" not in text, script.name
        assert "secretmanager" not in text, script.name


def test_gate_definition_is_shared():
    """local_overlay's write-back gate and configure_logging's format switch
    must read the same signal list as the QBO gate — the lists drifted once
    (the K_JOB fiction) and a stale copy is exactly how a write-back silently
    stops firing."""
    for rel in ("core/providers/monitoring/local_overlay.py", "core/logging_config.py"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "from core.cloud_runtime import on_cloud" in text, rel
