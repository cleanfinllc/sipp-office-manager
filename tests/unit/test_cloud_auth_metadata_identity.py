"""In-cloud identity: a Cloud Run job mints its IAP token from the metadata
server, never from gcloud.

The sipp-autotest job has no gcloud binary, no user session, and no
impersonation to do — it already RUNS AS the runner SA that sits on the IAP
allow-list. CLOUD_RUN_JOB is the gate (the truth; CLOUD_RUN=1 is exported for
local compose too — the K_JOB/CLOUD_RUN_JOB trap, CLAUDE.md 2026-08-17).
"""
from __future__ import annotations

import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import tests.cloud_auth as ca  # noqa: E402


class _Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_cloud_run_job_uses_the_metadata_server(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["flavor"] = req.headers.get("Metadata-flavor")
        return _Resp(b"tok-from-metadata")

    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    monkeypatch.setenv("IAP_CLIENT_ID", "aud-123")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert ca.identity_token() == "tok-from-metadata"
    assert "metadata.google.internal" in seen["url"]
    assert "audience=aud-123" in seen["url"]
    assert seen["flavor"] == "Google"


def test_compose_cloud_run_flag_does_not_trigger_the_metadata_path(monkeypatch):
    """CLOUD_RUN=1 (exported unconditionally by cloud-entrypoint.sh, local
    compose included) must NOT route to a metadata server that isn't there."""
    monkeypatch.delenv("CLOUD_RUN_JOB", raising=False)
    monkeypatch.setenv("CLOUD_RUN", "1")
    monkeypatch.setenv("IAP_CLIENT_ID", "aud-123")

    def must_not_be_called(*a, **kw):
        raise AssertionError("metadata server must not be consulted")

    monkeypatch.setattr(urllib.request, "urlopen", must_not_be_called)
    # The gcloud leg is stubbed: this test pins only the branch decision.
    monkeypatch.setattr(ca, "_ensure_cli_token_fresh", lambda: None)
    monkeypatch.setattr(ca, "iap_domain", lambda: "")

    class R:
        returncode = 0
        stdout = "gcloud-tok\n"
        stderr = ""

    monkeypatch.setattr(ca, "_run", lambda cmd, **kw: R())
    assert ca.identity_token() == "gcloud-tok"


def test_empty_metadata_token_is_a_loud_error(monkeypatch):
    monkeypatch.setenv("CLOUD_RUN_JOB", "1")
    monkeypatch.setenv("IAP_CLIENT_ID", "aud-123")
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(b""))
    try:
        ca.identity_token()
        raise AssertionError("expected RuntimeError")
    except RuntimeError as exc:
        assert "empty identity token" in str(exc)
