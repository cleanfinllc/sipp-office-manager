"""The dashboard probe must work through IAP — and a redirect is NOT a pass.

F-2 (2026-08-16): `dashboard_local` is a CRITICAL check, and in the W5 GCP
topology it could never pass — the GCP program set no DASHBOARD_URL on jobs
(AWS and Azure both do), and the two compose-era fallback URLs resolve to
nothing inside a Cloud Run job. Production infra_check was therefore
permanently RED regardless of actual dashboard health.

The naive fix is a trap the operator explicitly declined: probing the IAP
domain unauthenticated gets a 302 to Google's login, and urllib FOLLOWS
redirects silently, so accounts.google.com's 200 would read as a healthy
dashboard — a false pass that stays green while production is down.

Decision (operator, 2026-08-16): IAP-authenticated probe, check stays
critical. The job runs as sipp-runner, which already holds
iap.httpsResourceAccessor and is an active dashboard user; the container
fetches an identity token from the metadata server with IAP_CLIENT_ID as the
audience and probes end-to-end (LB -> cert -> IAP -> dashboard).
"""
from __future__ import annotations

import importlib.util
import io
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py"

METADATA_HOST = "metadata.google.internal"


@pytest.fixture(scope="module")
def infra():
    spec = importlib.util.spec_from_file_location("run_infra_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    return mod


class _FakeHTTP:
    """Canned urlopen: metadata token + dashboard responses, no network."""

    def __init__(self, dashboard_status=200, dashboard_body=b'{"status": "ok"}',
                 redirect_to=None):
        self.requests: list[urllib.request.Request] = []
        self.dashboard_status = dashboard_status
        self.dashboard_body = dashboard_body
        self.redirect_to = redirect_to

    def __call__(self, req, timeout=None, **kw):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.requests.append(req)
        if METADATA_HOST in url:
            resp = io.BytesIO(b"fake-identity-token")
            resp.status = 200
            return resp
        if self.redirect_to:
            raise urllib.error.HTTPError(url, 302, "Found",
                                         {"Location": self.redirect_to}, io.BytesIO(b""))
        if self.dashboard_status >= 400:
            raise urllib.error.HTTPError(url, self.dashboard_status, "err", {},
                                         io.BytesIO(self.dashboard_body))
        resp = io.BytesIO(self.dashboard_body)
        resp.status = self.dashboard_status
        return resp


@pytest.fixture
def cloud_env(monkeypatch):
    monkeypatch.setenv("DASHBOARD_URL", "https://dash.example.com")
    monkeypatch.setenv("IAP_CLIENT_ID", "iap-client-123")
    monkeypatch.setenv("K_JOB", "sipp-infra-check")


def test_iap_probe_sends_bearer_token_with_the_iap_audience(infra, cloud_env,
                                                            monkeypatch):
    fake = _FakeHTTP()
    monkeypatch.setattr(infra, "_urlopen_no_redirect", fake, raising=False)
    infra.check_dashboard_local()   # must not raise

    md = [r for r in fake.requests if METADATA_HOST in r.full_url]
    assert md, "never fetched an identity token from the metadata server"
    assert "audience=iap-client-123" in md[0].full_url
    assert md[0].headers.get("Metadata-flavor") == "Google"

    dash = [r for r in fake.requests if "dash.example.com" in r.full_url]
    assert dash, "never probed the dashboard"
    assert dash[0].headers.get("Authorization") == "Bearer fake-identity-token"


def test_an_iap_redirect_is_a_failure_not_a_pass(infra, cloud_env, monkeypatch):
    """The exact false-pass the operator declined: 302 -> accounts.google.com."""
    fake = _FakeHTTP(redirect_to="https://accounts.google.com/signin")
    monkeypatch.setattr(infra, "_urlopen_no_redirect", fake, raising=False)
    with pytest.raises(RuntimeError) as exc:
        infra.check_dashboard_local()
    msg = str(exc.value).lower()
    assert "redirect" in msg or "302" in msg or "iap" in msg


def test_dashboard_5xx_through_iap_is_a_failure(infra, cloud_env, monkeypatch):
    fake = _FakeHTTP(dashboard_status=503)
    monkeypatch.setattr(infra, "_urlopen_no_redirect", fake, raising=False)
    with pytest.raises(Exception):
        infra.check_dashboard_local()


def test_whitespace_env_values_fall_back_to_local_probing(infra, monkeypatch):
    """Backstop secrets must not select the IAP path with garbage values."""
    monkeypatch.setenv("DASHBOARD_URL", "\n")
    monkeypatch.setenv("IAP_CLIENT_ID", " ")
    monkeypatch.delenv("K_JOB", raising=False)
    # 503 on every non-metadata URL so the compose fallbacks fail regardless of
    # whether a real local stack happens to be listening on :5050.
    fake = _FakeHTTP(dashboard_status=503)
    monkeypatch.setattr(infra, "_urlopen_no_redirect", fake, raising=False)
    with pytest.raises(RuntimeError):
        infra.check_dashboard_local()   # both compose fallbacks unreachable here
    assert not any(METADATA_HOST in r.full_url for r in fake.requests), (
        "whitespace IAP_CLIENT_ID still triggered a metadata token fetch"
    )


def test_gcp_program_sets_dashboard_url_and_iap_client_id_on_jobs():
    """AWS (__main__.py:564) and Azure (:428) set DASHBOARD_URL on jobs; the GCP
    program set neither var, which is what made F-2 structural."""
    src = (ROOT / "infra" / "gcp" / "__main__.py").read_text(encoding="utf-8")
    assert '"DASHBOARD_URL"' in src, "GCP program does not set DASHBOARD_URL on jobs"
    assert '"IAP_CLIENT_ID"' in src, "GCP program does not set IAP_CLIENT_ID on jobs"
