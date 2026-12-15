"""CLOUD_PLATFORM single-flag runtime tests (PR 6)."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OPS_PY = ROOT / "dashboard" / "blueprints" / "ops.py"


def test_ops_py_azure_501_branch():
    # The "Run agent" button must return an honest 501 on Azure/AWS, not a
    # Google auth 500. Source guard: ops.py branches azure/aws BEFORE the
    # cloud path. (W12 made the message an f-string covering both clouds, so
    # the guard matches the branch + message stem, not the old literal.)
    src = OPS_PY.read_text(encoding="utf-8")
    assert '("azure", "aws")' in src
    assert "not yet wired for cloud=" in src
    assert "501" in src


def test_agent_dispatch_mode_reads_cloud_platform(monkeypatch):
    """The env reading itself, asserted on behaviour rather than on a string.

    It used to be inline in ops.py and was guarded by scanning that file for
    "CLOUD_PLATFORM". It now lives in ONE place, dashboard/state.py, because
    /api/execute and /api/ap/fetch-mail must agree about where an agent runs —
    two copies of the predicate would let the same host answer differently
    depending on which button was pressed. A source scan could not follow that
    move; this exercises the function.
    """
    from dashboard.state import agent_dispatch_mode
    for k in ("CLOUD_PLATFORM", "CLOUD_RUN", "K_SERVICE"):
        monkeypatch.delenv(k, raising=False)
    assert agent_dispatch_mode() == "local"

    for platform in ("azure", "aws"):
        monkeypatch.setenv("CLOUD_PLATFORM", platform)
        assert agent_dispatch_mode() == platform, (
            "an unwired cloud must be named so the caller can answer 501")

    monkeypatch.setenv("CLOUD_PLATFORM", "gcp")
    assert agent_dispatch_mode() == "cloud"

    # CLOUD_RUN=1 is exported by cloud-entrypoint.sh for LOCAL DOCKER too, so a
    # compose dashboard dispatches Cloud Run jobs. Existing behaviour, pinned.
    monkeypatch.delenv("CLOUD_PLATFORM", raising=False)
    monkeypatch.setenv("CLOUD_RUN", "1")
    assert agent_dispatch_mode() == "cloud"


def _clear_cred_env(monkeypatch) -> None:
    # test_deploy_dispatch imports deploy.py, which setdefaults
    # GOOGLE_APPLICATION_CREDENTIALS process-wide when ~/.config/gcloud-sipp
    # exists — that breaks GDriveFileStore construction in later tests.
    for k in ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CREDENTIALS_JSON", "CLOUDSDK_CONFIG"):
        monkeypatch.delenv(k, raising=False)


def test_storage_factory_azure_falls_to_gdrive(monkeypatch):
    # CLOUD_PLATFORM=azure + no GCS_BUCKET -> GDriveFileStore (Drive works on
    # Azure via the auto path; SECRET_GDRIVE_TOKEN arrives via PR 2).
    monkeypatch.setenv("CLOUD_PLATFORM", "azure")
    for k in ("K_SERVICE", "K_JOB", "CLOUD_RUN", "GCS_BUCKET", "S3_BUCKET",
              "SHAREPOINT_SITE_ID", "ONEDRIVE_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    _clear_cred_env(monkeypatch)
    from core.providers.storage.factory import get_storage_provider
    assert type(get_storage_provider()).__name__ == "GDriveFileStore"


def test_storage_factory_unset_platform_is_not_cloud(monkeypatch):
    monkeypatch.delenv("CLOUD_PLATFORM", raising=False)
    for k in ("K_SERVICE", "K_JOB", "CLOUD_RUN", "GCS_BUCKET", "S3_BUCKET",
              "SHAREPOINT_SITE_ID", "ONEDRIVE_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    _clear_cred_env(monkeypatch)
    from core.providers.storage.factory import get_storage_provider
    assert get_storage_provider() is not None


def test_ppa_invoicing_on_cloud_accepts_cloud_platform(monkeypatch):
    for k in ("K_SERVICE", "K_JOB", "CLOUD_RUN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLOUD_PLATFORM", "azure")
    from agents.ppa_invoicing import PPAInvoicingAgent
    assert PPAInvoicingAgent._on_cloud_run() is True


def test_is_headless_accepts_cloud_platform(monkeypatch):
    for k in ("K_SERVICE", "CLOUD_RUN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLOUD_PLATFORM", "gcp")
    from core.google_oauth import is_headless
    assert is_headless() is True


ENTRYPOINT = ROOT / "scripts" / "cloud-entrypoint.sh"


def test_entrypoint_does_not_unconditionally_claim_cloud_run():
    # `export CLOUD_RUN=1` at the top of every container re-armed the
    # CLOUD_RUN-means-GCP branches the pulumi program deliberately avoids on
    # Azure. The export must be gated on CLOUD_PLATFORM being unset or gcp.
    src = ENTRYPOINT.read_text(encoding="utf-8")
    lines = [ln.rstrip("\r") for ln in src.splitlines()]
    assert "export CLOUD_RUN=1" not in lines, "unconditional export CLOUD_RUN=1 is back"
    gate = next((i for i, ln in enumerate(lines) if "CLOUD_PLATFORM" in ln and "gcp" in ln), None)
    exp = next((i for i, ln in enumerate(lines) if ln.strip() == "export CLOUD_RUN=1"), None)
    assert gate is not None and exp is not None and gate < exp, \
        "CLOUD_RUN export must sit inside a CLOUD_PLATFORM gate"


def test_entrypoint_skips_dashboard_migrate_on_azure():
    # On Azure the dashboard only carries the APP password; the cold-start
    # migrate could never authenticate as the DDL role and WARNed on every
    # start while doing nothing. The bootstrap job owns migrations there.
    src = ENTRYPOINT.read_text(encoding="utf-8")
    assert 'CLOUD_PLATFORM:-}" = "azure"' in src
    assert "sipp-db-bootstrap owns migrations" in src
