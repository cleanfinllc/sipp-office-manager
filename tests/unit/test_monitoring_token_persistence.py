"""Rotated monitoring tokens must survive an ephemeral cloud container.

Found 2026-08-16 by the autonomous production loop (finding F-6). Enphase and
Tesla rotate their refresh token on EVERY use, so persistence is a correctness
requirement — `local_overlay.py` says exactly that in its own docstring. It
solved the problem for Docker Compose, where `credentials/` is bind-mounted
read-write, and not for Cloud Run, where:

  * the writable store `credentials/monitoring-tokens.json` is NOT in the image
    (measured against the deployed digest), and the filesystem is ephemeral, and
  * unlike `core/mcp_oauth.py`, the overlay had no Secret Manager write-back.

So every execution replayed the seed token baked in at build time — already
consumed and rotated away — and the provider looked revoked. `/api/infra-check`
reported "Enphase auth ok path failed: no systems returned".

A second, independent gap: the runner SA held only
`roles/secretmanager.secretAccessor`, which cannot add a version. Write-back is
fire-and-forget, so it would have failed silently even where the code existed —
`mcp-powertrack-tokens` is written by mcp_oauth.py on every refresh and is
subject to the same wall.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GCP_PROGRAM = ROOT / "infra" / "gcp" / "__main__.py"

SECRET_NAME = "monitoring-tokens"
ENV_VAR = "SECRET_MONITORING_TOKENS"


@pytest.fixture
def overlay(monkeypatch, tmp_path):
    from core.providers.monitoring import local_overlay as mod
    monkeypatch.setattr(mod, "SEED_FILE", tmp_path / "seed.json")
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(tmp_path / "store.json"))
    for v in ("K_SERVICE", "K_JOB", "CLOUD_PLATFORM", ENV_VAR):
        monkeypatch.delenv(v, raising=False)
    return mod


def test_cloud_secret_is_read_when_no_local_store(overlay, monkeypatch):
    """In a fresh cloud container the secret is the only surviving copy."""
    monkeypatch.setenv(ENV_VAR, json.dumps({"enphase": {"refresh_token": "from-secret"}}))
    assert overlay.load_section("enphase").get("refresh_token") == "from-secret"


def test_local_store_wins_over_the_cloud_secret(overlay, monkeypatch):
    """A rotation written during THIS execution must not be shadowed.

    The env secret is resolved at container start; the store holds anything
    rotated since. Newest must win or the process replays its own dead token.
    """
    monkeypatch.setenv(ENV_VAR, json.dumps({"enphase": {"refresh_token": "stale"}}))
    overlay.save_section("enphase", {"refresh_token": "rotated-just-now"})
    assert overlay.load_section("enphase").get("refresh_token") == "rotated-just-now"


def test_whitespace_secret_is_ignored(overlay, monkeypatch):
    """deploy.py seeds unset secrets with whitespace; it must not blow up."""
    monkeypatch.setenv(ENV_VAR, "\n")
    assert overlay.load_section("enphase") == {}


def test_rotation_writes_back_to_secret_manager_in_cloud(overlay, monkeypatch):
    """The whole point: a cloud rotation must leave the container."""
    calls = []
    monkeypatch.setattr(overlay, "_write_token_to_secret_manager",
                        lambda name, payload: calls.append((name, payload)),
                        raising=False)
    monkeypatch.setenv("K_SERVICE", "sipp-dashboard")   # Cloud Run runtime
    overlay.save_section("enphase", {"refresh_token": "rotated"})
    assert calls, (
        "no Secret Manager write-back on rotation — the token dies with the "
        "container and the next execution replays a consumed one"
    )
    name, payload = calls[0]
    assert name == SECRET_NAME
    assert json.loads(payload)["enphase"]["refresh_token"] == "rotated"


def test_rotation_writes_back_in_a_cloud_run_JOB(overlay, monkeypatch):
    """Jobs set CLOUD_RUN_JOB — K_SERVICE exists only on services, and K_JOB
    does not exist at all.

    Found live 2026-08-17T00:11Z by the forced-rotation test: the gate listed
    the fictional K_JOB (copied from configure_logging, where LOG_FORMAT=json
    masked it), every signal was absent inside the real job, the write-back
    silently skipped, and the freshly rotated Enphase chain died with the
    container. IAM and the writer were both fine — the detection was.
    """
    calls = []
    monkeypatch.setattr(overlay, "_write_token_to_secret_manager",
                        lambda name, payload: calls.append(name), raising=False)
    monkeypatch.setenv("CLOUD_RUN_JOB", "sipp-infra-check")
    overlay.save_section("enphase", {"refresh_token": "rotated-in-job"})
    assert calls == [SECRET_NAME], (
        "a Cloud Run JOB rotation was not written back — CLOUD_RUN_JOB is the "
        "runtime-injected signal for jobs; K_JOB is fiction"
    )


def test_compose_entrypoint_flag_does_not_count_as_cloud(overlay, monkeypatch):
    """cloud-entrypoint.sh exports CLOUD_RUN=1 and docker-compose runs that
    same entrypoint, so CLOUD_RUN is set in LOCAL containers too. Trusting it
    would push developer rotations into the tenant's Secret Manager."""
    calls = []
    monkeypatch.setattr(overlay, "_write_token_to_secret_manager",
                        lambda name, payload: calls.append(name), raising=False)
    monkeypatch.setenv("CLOUD_RUN", "1")
    overlay.save_section("enphase", {"refresh_token": "compose-local"})
    assert not calls, (
        "CLOUD_RUN alone triggered a write-back — that flag is set by the "
        "entrypoint even under docker-compose"
    )


def test_no_write_back_outside_a_cloud_runtime(overlay, monkeypatch):
    """Local dev must not push developer tokens into the tenant's secrets."""
    calls = []
    monkeypatch.setattr(overlay, "_write_token_to_secret_manager",
                        lambda name, payload: calls.append(name), raising=False)
    overlay.save_section("enphase", {"refresh_token": "local-only"})
    assert not calls, "wrote a local token back to Secret Manager"


def test_pulumi_grants_version_add_on_rotating_secrets():
    """secretAccessor cannot add a version — write-back needs versionAdder."""
    src = GCP_PROGRAM.read_text(encoding="utf-8")
    assert "secretVersionAdder" in src, (
        "the runner SA holds only roles/secretmanager.secretAccessor, which "
        "cannot add a secret version. Every rotation write-back — including "
        "mcp_oauth.py's existing one for mcp-powertrack-tokens — fails "
        "fire-and-forget."
    )
    assert f'"{SECRET_NAME}"' in src, f"{SECRET_NAME} is not declared in the GCP program"
    assert ENV_VAR in src, f"{ENV_VAR} is not mounted into the jobs"


def test_deploy_uploads_the_initial_token_store():
    import deploy
    assert any(v == SECRET_NAME for v in deploy._SECRET_FILE_MAP.values()), (
        f"deploy.py never uploads {SECRET_NAME}, so the first cloud run has no "
        "rotated tokens to read"
    )


# ── AlsoEnergy cache rides the same overlay ──────────────────────────────────


def test_ae_save_routes_to_overlay_section(monkeypatch, tmp_path):
    """AE _save_token_cache must persist via the overlay (which on cloud
    writes the monitoring-tokens secret), not only the ephemeral file."""
    import core.providers.monitoring.alsoenergy_client as ae
    ae._token_mem.clear()

    saved = {}
    monkeypatch.setattr(ae, "save_section",
                        lambda name, values: saved.update({name: dict(values)}))
    ae._save_token_cache({"access_token": "at", "expires_at": 123})
    assert saved.get("alsoenergy") == {"access_token": "at", "expires_at": 123}
    assert saved, "AE cache did not reach the overlay — rotation dies with the container"


def test_ae_load_prefers_overlay_over_legacy_file(monkeypatch, tmp_path):
    """On a cloud container there is no file; the overlay (cloud secret → store)
    must supply the token."""
    import core.providers.monitoring.alsoenergy_client as ae
    import core.providers.monitoring.local_overlay as overlay

    ae._token_mem.clear()
    monkeypatch.setattr(overlay, "SEED_FILE", tmp_path / "seed.json")
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(tmp_path / "store.json"))
    monkeypatch.setenv("SECRET_MONITORING_TOKENS",
                       json.dumps({"alsoenergy": {"access_token": "from-secret", "expires_at": 1 << 62}}))
    for v in ("K_SERVICE", "CLOUD_RUN_JOB", "CLOUD_PLATFORM"):
        monkeypatch.delenv(v, raising=False)

    cache = ae._load_token_cache()
    assert cache.get("access_token") == "from-secret"


def test_ae_load_falls_back_to_legacy_file(monkeypatch, tmp_path):
    """Old local checkouts still read the file when no overlay exists."""
    import core.providers.monitoring.alsoenergy_client as ae
    import core.providers.monitoring.local_overlay as overlay

    ae._token_mem.clear()
    monkeypatch.setattr(overlay, "SEED_FILE", tmp_path / "seed.json")
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(tmp_path / "store.json"))
    monkeypatch.setenv("SECRET_MONITORING_TOKENS", "\n")  # whitespace = unset
    for v in ("K_SERVICE", "CLOUD_RUN_JOB", "CLOUD_PLATFORM"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(ae, "TOKEN_CACHE_FILE", str(tmp_path / "ae_cache.json"))
    (tmp_path / "ae_cache.json").write_text(
        json.dumps({"access_token": "from-file", "expires_at": 1 << 62}))

    cache = ae._load_token_cache()
    assert cache.get("access_token") == "from-file"


def test_ae_cloud_writeback_fires_together_with_overlay_save(
    monkeypatch, tmp_path
):
    """End-to-end: saving an AE rotation on a cloud runtime must reach the
    monitoring-tokens secret (the file is ephemeral and may not exist)."""
    import core.providers.monitoring.alsoenergy_client as ae
    import core.providers.monitoring.local_overlay as overlay

    ae._token_mem.clear()
    monkeypatch.setattr(overlay, "SEED_FILE", tmp_path / "seed.json")
    monkeypatch.setenv("MONITORING_TOKEN_STORE", str(tmp_path / "store.json"))
    monkeypatch.setenv("CLOUD_RUN_JOB", "sipp-om-manager")
    calls = []
    monkeypatch.setattr(
        overlay, "_write_token_to_secret_manager",
        lambda name, payload: calls.append((name, payload)), raising=False)

    ae._save_token_cache({"access_token": "at", "expires_at": 1 << 62})

    assert calls, "AE rotation did not write back to the cloud secret"
    assert calls[0][0] == SECRET_NAME
    assert json.loads(calls[0][1])["alsoenergy"]["access_token"] == "at"
