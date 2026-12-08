"""Pins the MCP OAuth token write-back — both writers of the token blob.

PowerTrack's MCP server (OAuth 2.1 + dynamic client registration) issues a NEW
refresh token on every refresh, so the blob is a rotating chain exactly like
Enphase/Tesla and QBO: whoever refreshes last holds the only usable token, and
a rotation that is not persisted past the container kills the chain.

Two defects, both live on 2026-08-22 when sipp-infra-check reported
``invalid_grant — refresh token does not exist``:

* ``mcp_token_manager._save_token_blob`` — the path the DAILY infra-check probe
  and every AE Live query use — wrote the file and had **no** write-back at all
  (the fetch-qbo-costs.py defect).
* ``mcp_oauth.FileTokenStorage._save`` — had one, gated on
  ``K_SERVICE or CLOUD_PLATFORM``, missing ``CLOUD_RUN_JOB``, so it never fired
  inside a Cloud Run *job* (the Enphase defect, e1dcb1a).

The gate belongs to core/cloud_runtime.py; a private copy is what drifted.
"""

import json
import sys
import types
from pathlib import Path

import pytest

from core import mcp_token_manager

REPO_ROOT = Path(__file__).resolve().parents[2]

BLOB = {
    "tokens": {"access_token": "at", "refresh_token": "rt-new"},
    "client_info": {"client_id": "cid", "client_secret": "sec"},
}

_RUNTIME_VARS = (
    "K_SERVICE",
    "CLOUD_RUN_JOB",
    "ECS_CONTAINER_METADATA_URI_V4",
    "AWS_EXECUTION_ENV",
    "CLOUD_PLATFORM",
    "CLOUD_RUN",
)


@pytest.fixture(autouse=True)
def _bare_env(monkeypatch):
    for var in _RUNTIME_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def written(monkeypatch, tmp_path):
    """Capture secret writes and redirect the token file into tmp_path."""
    calls = []

    def _fake_write(secret_name, payload):
        calls.append((secret_name, payload))

    fake_oauth = types.ModuleType("core.mcp_oauth")
    fake_oauth._write_token_to_secret_manager = _fake_write
    fake_oauth.token_secret_name = lambda key: f"mcp-{key}-tokens"
    monkeypatch.setitem(sys.modules, "core.mcp_oauth", fake_oauth)
    monkeypatch.setattr(mcp_token_manager, "_CREDS_DIR", tmp_path)
    return calls


def test_cloud_run_job_persists_the_rotation(monkeypatch, tmp_path, written):
    """The daily infra-check probe runs as a Cloud Run JOB. This is the case
    that silently did nothing and killed the chain."""
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")

    mcp_token_manager._save_token_blob("powertrack", BLOB)

    assert len(written) == 1
    name, payload = written[0]
    assert name == "mcp-powertrack-tokens"
    # Byte-identical to the file, or the next container starts from a token
    # the file no longer holds.
    assert payload == (tmp_path / "mcp_powertrack_tokens.json").read_bytes()
    assert json.loads(payload)["tokens"]["refresh_token"] == "rt-new"


def test_k_service_persists_the_rotation(monkeypatch, written):
    monkeypatch.setenv("K_SERVICE", "sipp-dashboard")

    mcp_token_manager._save_token_blob("powertrack", BLOB)

    assert len(written) == 1


def test_compose_entrypoint_flag_does_not_count_as_cloud(monkeypatch, written):
    """cloud-entrypoint.sh exports CLOUD_RUN=1 in LOCAL compose containers too;
    trusting it pushes dev rotations into the tenant's Secret Manager."""
    monkeypatch.setenv("CLOUD_RUN", "1")

    mcp_token_manager._save_token_blob("powertrack", BLOB)

    assert written == []


def test_bare_env_writes_the_file_only(tmp_path, written):
    mcp_token_manager._save_token_blob("powertrack", BLOB)

    assert written == []
    assert json.loads((tmp_path / "mcp_powertrack_tokens.json").read_text()) == BLOB


def test_write_back_failure_does_not_raise(monkeypatch, tmp_path):
    """The refresh already succeeded; losing the write-back is a warning for
    the NEXT run, never a failure of this one."""
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    monkeypatch.setattr(mcp_token_manager, "_CREDS_DIR", tmp_path)

    fake_oauth = types.ModuleType("core.mcp_oauth")

    def _boom(secret_name, payload):
        raise RuntimeError("secret manager down")

    fake_oauth._write_token_to_secret_manager = _boom
    fake_oauth.token_secret_name = lambda key: f"mcp-{key}-tokens"
    monkeypatch.setitem(sys.modules, "core.mcp_oauth", fake_oauth)

    mcp_token_manager._save_token_blob("powertrack", BLOB)  # must not raise

    assert json.loads((tmp_path / "mcp_powertrack_tokens.json").read_text()) == BLOB


def test_refresh_persists_the_new_token(monkeypatch, tmp_path, written):
    """The whole point: _refresh_token replaces the token dict (PowerTrack
    rotates the refresh token), and that replacement must reach the secret."""
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    (tmp_path / "mcp_powertrack_tokens.json").write_text(json.dumps({
        "tokens": {"access_token": "old", "refresh_token": "rt-old"},
        "client_info": {"client_id": "cid", "client_secret": "sec"},
    }))
    monkeypatch.setattr(
        mcp_token_manager, "_discover_token_endpoint", lambda url: "https://x/token")

    class _Resp:
        def read(self):
            return json.dumps(
                {"access_token": "at-new", "refresh_token": "rt-rotated"}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(mcp_token_manager.urllib.request, "urlopen",
                        lambda *a, **k: _Resp())

    token = mcp_token_manager._refresh_token("powertrack", "https://x")

    assert token == "at-new"
    assert len(written) == 1
    assert json.loads(written[0][1])["tokens"]["refresh_token"] == "rt-rotated"


def test_both_writers_share_one_gate_and_one_secret_name():
    """mcp_oauth's FileTokenStorage and mcp_token_manager write the SAME blob.
    A private gate list or a hand-built secret name in either is how they
    diverge — one had a write-back and one had none."""
    for rel in ("core/mcp_oauth.py", "core/mcp_token_manager.py"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "from core.cloud_runtime import on_cloud" in text, rel
        assert 'os.environ.get("K_SERVICE")' not in text, rel
        assert 'f"mcp-{' not in text.replace(
            'return f"mcp-{server_key}-tokens"', ""), rel


def test_secret_name_matches_the_deploy_map():
    """token_secret_name must agree with deploy.py's _SECRET_FILE_MAP, or the
    rotation lands in a secret cloud-entrypoint.sh never reads back."""
    from core.mcp_oauth import token_secret_name

    deploy_text = (REPO_ROOT / "deploy.py").read_text(encoding="utf-8")
    assert (f'"credentials/mcp_powertrack_tokens.json":   '
            f'"{token_secret_name("powertrack")}"') in deploy_text
