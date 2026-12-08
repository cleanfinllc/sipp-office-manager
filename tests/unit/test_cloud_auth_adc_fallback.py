"""A reauth-blocked gcloud user token must not block the cloud test harness.

Google Cloud session control (a Workspace org policy) periodically demands a
REAUTHENTICATION challenge on gcloud's own credential store, independent of the
OAuth refresh token's normal lifetime::

    ERROR: (gcloud.auth.print-access-token) There was a problem refreshing your
    current auth tokens: Reauthentication failed. cannot prompt during
    non-interactive execution.

``deploy.py`` already carries this mitigation (measured 2026-08-17, a deploy
died at the auth gate mid-session); ``tests/cloud_auth.py`` — what
``test_cloud_deploy.py`` and the autonomous harness actually shell out
through — had none of it, which is why session.py / telemetry.py / verify.py
all hard-failed identically on 2026-08-18 even though ADC can (not always —
both stores CAN expire together, measured the same day) survive the exact
challenge that catches the user token.

Unlike deploy.py's version, this module must NEVER attempt an interactive
login: it is imported by pytest and by non-interactive automation (Cline, the
orchestrator), so on a double-stale credential it must fall through to the
caller's existing RuntimeError, never block on a prompt.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "tests" / "cloud_auth.py"


@pytest.fixture
def ca():
    """Import tests/cloud_auth.py fresh so module-level delegation state
    (_CLI_TOKEN_CHECKED / _CLI_TOKEN_FROM_ADC / _CLI_TOKEN_EXPIRY) is not
    shared across tests."""
    spec = importlib.util.spec_from_file_location("cloud_auth_under_test", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop(spec.name, None)


class _Creds:
    token = "adc-token-sentinel"   # not "ya29.*" — that shape is a real Google
    # OAuth token prefix and gitleaks flags it as a generic-api-key; a fixture
    # that trips the secret scanner trains people to ignore it.
    expiry = None

    def refresh(self, _request):
        pass


def _adc_ok(monkeypatch):
    import google.auth
    monkeypatch.setattr(google.auth, "default", lambda **kw: (_Creds(), "proj"))


def _adc_dead(monkeypatch):
    import google.auth
    monkeypatch.setattr(
        google.auth, "default",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("Reauthentication is needed")))


def test_healthy_user_token_needs_no_delegation(ca, monkeypatch):
    monkeypatch.setattr(
        ca.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0] if a else [], 0))
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)

    ca._ensure_cli_token_fresh()

    assert ca._CLI_TOKEN_FROM_ADC is False
    import os
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in os.environ


def test_stale_user_token_with_healthy_adc_delegates_silently(ca, monkeypatch):
    """The whole point: no exception, no prompt, the CLI keeps working."""
    _adc_ok(monkeypatch)
    monkeypatch.setattr(
        ca.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0] if a else [], 1))
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)

    ca._ensure_cli_token_fresh()   # must not raise

    assert ca._CLI_TOKEN_FROM_ADC is True
    import os
    assert os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN") == "adc-token-sentinel"


def test_both_credentials_stale_does_not_raise_or_prompt(ca, monkeypatch):
    """No credential to delegate to. This module must fall through quietly —
    the caller's existing RuntimeError (e.g. dashboard_url()'s "Cannot resolve
    dashboard URL") is the honest failure, not an interactive login attempt."""
    _adc_dead(monkeypatch)
    monkeypatch.setattr(
        ca.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0] if a else [], 1))
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)

    ca._ensure_cli_token_fresh()   # must not raise, must not block

    assert ca._CLI_TOKEN_FROM_ADC is False
    import os
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in os.environ


def test_delegated_token_is_reminted_before_it_expires(ca, monkeypatch):
    """An ADC access token lives ~1h; a convergence loop session can run
    longer. Minting once and never again would go stale mid-session."""
    _adc_ok(monkeypatch)
    ca._CLI_TOKEN_FROM_ADC = True
    ca._CLI_TOKEN_EXPIRY = 0.0   # already "expired"
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)

    ca._ensure_cli_token_fresh()

    import os
    assert os.environ["CLOUDSDK_AUTH_ACCESS_TOKEN"] == "adc-token-sentinel"
    assert ca._CLI_TOKEN_EXPIRY > 0


def test_the_check_runs_once_per_process_not_once_per_call(ca, monkeypatch):
    """A fresh gcloud subprocess on every single call (session.py mints a
    token, then telemetry.py correlates, then probe.py reads /api/runs, ...)
    would probe auth health dozens of times per session. Cache the decision."""
    calls = {"n": 0}

    def _fake_run(*a, **k):
        calls["n"] += 1
        return subprocess.CompletedProcess(a[0] if a else [], 0)

    monkeypatch.setattr(ca.subprocess, "run", _fake_run)
    ca._ensure_cli_token_fresh()
    ca._ensure_cli_token_fresh()
    ca._ensure_cli_token_fresh()
    assert calls["n"] == 1


def test_a_user_token_that_dies_mid_session_is_bridged_on_the_next_probe(ca, monkeypatch):
    """The documented failure this ceiling exists for.

    A suite can START with a healthy user token and outlive the Workspace
    reauthentication window. Measured 2026-09-24: the check was recorded as done
    on the first healthy call, so when the challenge arrived minutes later the
    ADC bridge was never consulted again and 8 tests failed with
    "Reauthentication failed. cannot prompt during non-interactive execution" —
    including gcloud-only ones. Re-probing after the TTL recovers them.
    """
    healthy = {"yes": True}
    calls = {"n": 0}

    def _fake_run(*a, **k):
        calls["n"] += 1
        return subprocess.CompletedProcess(a[0] if a else [], 0 if healthy["yes"] else 1)

    monkeypatch.setattr(ca.subprocess, "run", _fake_run)
    monkeypatch.delenv("CLOUDSDK_AUTH_ACCESS_TOKEN", raising=False)

    ca._ensure_cli_token_fresh()               # healthy at t0
    assert ca._CLI_TOKEN_FROM_ADC is False
    assert calls["n"] == 1

    # ... minutes later the user token is challenged, and ADC is still good.
    healthy["yes"] = False
    _adc_ok(monkeypatch)
    ca._CLI_TOKEN_CHECKED_AT = 0.0             # age the cached decision past the TTL
    ca._ensure_cli_token_fresh()

    assert ca._CLI_TOKEN_FROM_ADC is True, (
        "a user token that dies mid-session must be bridged to ADC, not cached as healthy"
    )
    import os
    assert os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN") == "adc-token-sentinel"


@pytest.mark.parametrize("fn_name", ["iap_domain", "dashboard_url", "identity_token", "gcloud_exec"])
def test_every_gcloud_entry_point_goes_through_the_seam(fn_name):
    """Guard against copy-paste drift: a fifth raw `subprocess.run(["gcloud"...])`
    call site added later without going through _ensure_cli_token_fresh() would
    reintroduce this exact outage silently. One seam; check the source, not
    just today's four call sites, so the check survives a refactor that adds
    a fifth without remembering to wire it in.
    """
    import inspect
    import tests.cloud_auth as ca_live
    src = inspect.getsource(getattr(ca_live, fn_name))
    assert "_ensure_cli_token_fresh()" in src, (
        f"{fn_name} calls gcloud but does not call _ensure_cli_token_fresh() first"
    )


def test_no_gcloud_or_pulumi_call_bypasses_the_bounded_seam():
    """A `gcloud run services describe` against a broken credential was
    measured live 2026-08-18 to run 20+ seconds past the token-refresh
    fallback's own bound — gcloud's HTTP-API surfaces retry a 401 before
    giving up, unlike the fast-failing `gcloud auth` subcommands. Every
    gcloud/pulumi subprocess call in the module must route through `_run()`,
    which enforces a hard timeout; a raw `subprocess.run(["gcloud"/"pulumi"...`
    added later — even one that DOES call `_ensure_cli_token_fresh()` first —
    would silently reopen the same multi-call hang once that call itself
    blocks past its own missing timeout.

    Scans the actual module source rather than trusting today's call sites,
    so it fails the moment someone adds a fifth one the wrong way — the two
    lines this allowlists are `_user_token_healthy` (subprocess.run's own
    `timeout=` kills the child directly; there is no unkillable thread to
    guard against) and `_run` itself (the seam's own implementation).
    """
    import tests.cloud_auth as ca_live
    src = Path(ca_live.__file__).read_text(encoding="utf-8")
    raw_calls = src.count("subprocess.run(")
    assert raw_calls == 2, (
        f"expected exactly 2 raw subprocess.run(...) call sites "
        f"(_user_token_healthy's own timeout=, and _run's implementation), "
        f"found {raw_calls} — a new one bypasses the bounded seam"
    )
