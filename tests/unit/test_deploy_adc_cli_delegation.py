"""A reauth-blocked user token must not block an unattended deploy.

Google Cloud session control (a Workspace org policy) periodically demands a
REAUTHENTICATION challenge, and only gcloud's own credential store carries the
requirement::

    ERROR: (gcloud.auth.print-access-token) There was a problem refreshing your
    current auth tokens: Reauthentication failed. cannot prompt during
    non-interactive execution.

ADC is not challenged the same way and refreshes cleanly at the same moment —
measured 2026-08-17, when a deploy died at the auth gate mid-session.

The tempting fix is to SKIP the check when ADC is valid. That is wrong, and
these tests pin why: roughly 25 gcloud CLI calls run across build/secrets/up,
so skipping only moves the failure from the first second into the middle of a
half-applied deploy. Supplying a working credential is the fix —
``CLOUDSDK_AUTH_ACCESS_TOKEN`` makes the CLI use a token minted from the ADC
(same identity, same cloud-platform scope), verified live including
``gcloud auth print-identity-token --impersonate-service-account`` for the IAP
probe.
"""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy.py"


@pytest.fixture
def dep():
    """Import deploy.py fresh so module-level delegation state is not shared."""
    spec = importlib.util.spec_from_file_location("deploy_adc_under_test", DEPLOY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop(spec.name, None)


@pytest.fixture(autouse=True)
def _no_deployer_key(monkeypatch):
    """These tests pin the PERSONAL-credential fallback. A host carrying
    credentials/gcp-deployer-key.json would otherwise take the deployer branch
    first and never reach it (tests/unit/test_deploy_deployer_key.py covers
    that branch)."""
    monkeypatch.setenv("SIPP_DEPLOYER_KEY_FILE", "")
    for var in ("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
                "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(var, raising=False)


class _Creds:
    token = "adc-token-sentinel"   # not "ya29.*": that shape is a real
    # Google OAuth token prefix and gitleaks flags it as a generic-api-key.
    # A fixture that trips the secret scanner trains people to ignore it.
    expiry = None

    def refresh(self, _request):
        pass


def _adc_ok(monkeypatch):
    import google.auth
    monkeypatch.setattr(google.auth, "default", lambda **kw: (_Creds(), "proj"))


def test_stale_user_token_with_healthy_adc_delegates_instead_of_prompting(
        dep, monkeypatch):
    """The whole point: no interactive prompt, no sys.exit, deploy continues."""
    _adc_ok(monkeypatch)
    monkeypatch.setattr(
        dep.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0] if a else [], 1))
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)

    called = []
    monkeypatch.setattr(dep, "_refuse_reauth_without_tty",
                        lambda: called.append("refused"))

    dep._ensure_gcp_auth()

    assert not called, (
        "a stale user token with healthy ADC must NOT reach the interactive "
        "re-auth path — that is what killed the unattended deploy")
    assert dep._CLI_TOKEN_FROM_ADC is True
    import os
    assert os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN") == "adc-token-sentinel"


def test_both_credentials_stale_still_refuses_without_a_tty(dep, monkeypatch):
    """Delegation must not become a way to skip the guard that stops a
    backgrounded pipeline hanging on a prompt nobody can see."""
    import google.auth
    monkeypatch.setattr(
        google.auth, "default",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("no ADC")))
    monkeypatch.setattr(
        dep.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0] if a else [], 1))

    hit = []
    monkeypatch.setattr(dep, "_refuse_reauth_without_tty",
                        lambda: hit.append(1) or sys.exit(1))
    with pytest.raises(SystemExit):
        dep._ensure_gcp_auth()
    assert hit, "with ADC also dead there is no credential to delegate to"


def test_the_user_token_probe_ignores_the_delegated_token(dep, monkeypatch):
    """Once delegated, `gcloud auth print-access-token` echoes the injected
    token and exits 0. If the probe inherited it, the check would confirm
    itself and report a reauth-blocked credential as healthy."""
    _adc_ok(monkeypatch)
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "injected-token-sentinel")

    seen = {}

    def _fake_run(cmd, **kw):
        if cmd[:3] == ["gcloud", "auth", "print-access-token"]:
            seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(dep.subprocess, "run", _fake_run)
    monkeypatch.setattr(dep, "_refuse_reauth_without_tty", lambda: None)
    dep._ensure_gcp_auth()

    assert seen.get("env") is not None, "the probe must pass an explicit env"
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in seen["env"]


def test_the_token_is_reminted_before_it_expires(dep, monkeypatch):
    """An ADC access token lives ~1h; a full deploy routinely runs longer.
    Minting once at the top would expire partway through — the same
    fails-halfway outcome this path exists to prevent."""
    _adc_ok(monkeypatch)
    dep._CLI_TOKEN_FROM_ADC = True
    dep._CLI_TOKEN_EXPIRY = 0.0          # already expired

    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)
    dep._refresh_cli_token_from_adc()
    import os
    assert os.environ["CLOUDSDK_AUTH_ACCESS_TOKEN"] == "adc-token-sentinel"
    assert dep._CLI_TOKEN_EXPIRY > 0

    # Fresh token: no re-mint (cheap no-op on every gcloud call).
    os.environ["CLOUDSDK_AUTH_ACCESS_TOKEN"] = "sentinel"
    dep._refresh_cli_token_from_adc()
    assert os.environ["CLOUDSDK_AUTH_ACCESS_TOKEN"] == "sentinel"


def test_refresh_is_a_no_op_when_not_delegated(dep, monkeypatch):
    """A normal deploy with a healthy user token must not have its CLI
    credential swapped out from under it."""
    dep._CLI_TOKEN_FROM_ADC = False
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)
    dep._refresh_cli_token_from_adc(force=True)
    import os
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in os.environ


def test_no_gcloud_call_bypasses_the_refresh_seam():
    """Every gcloud invocation must go through run() or _gcloud_run().

    Patching only the call sites someone happened to notice is exactly how the
    Graph ``/me`` defect survived — the storage half was fixed at one call site
    while all 21 mail calls kept the bug. Grep for the shape.

    Two exemptions, both deliberate: the user-token probe (which must test the
    REAL credential store) and the interactive `gcloud auth login` commands
    (which must not run under a delegated token).
    """
    src = DEPLOY.read_text(encoding="utf-8")
    allowed = ('["gcloud", "auth", "print-access-token"]',
               '_gcloud_login_cmd')
    offenders = []
    for m in re.finditer(r'subprocess\.run\(\s*\n?\s*\[\"gcloud\"[^\]]*\]', src):
        frag = m.group(0)
        if any(a in frag for a in allowed):
            continue
        offenders.append(f"line {src[:m.start()].count(chr(10)) + 1}: "
                         f"{' '.join(frag.split())[:70]}")
    assert not offenders, (
        "raw subprocess.run(['gcloud', ...]) bypasses the delegated-token "
        "refresh and will use a stale token on a long deploy:\n  "
        + "\n  ".join(offenders)
        + "\nUse _gcloud_run() (or run(), which refreshes too).")


def test_run_refreshes_for_gcloud_commands_only(dep, monkeypatch):
    calls = []
    monkeypatch.setattr(dep, "_refresh_cli_token_from_adc",
                        lambda *a, **k: calls.append(1))
    monkeypatch.setattr(dep.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess([], 0))
    dep.run(["gcloud", "secrets", "list"], check=False)
    assert len(calls) == 1
    dep.run(["docker", "build", "."], check=False)
    assert len(calls) == 1, "non-gcloud commands need no CLI token"
