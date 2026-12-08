"""An expired personal login must not block a deploy when the deployer key exists.

The operator's gcloud user token and ADC are both personal Google credentials
under the Workspace session-length reauth policy. The ADC bridge
(test_deploy_adc_cli_delegation.py) covers only the case where ONE of them is
alive; measured 2026-10-19 both had expired together, and every unattended
caller (deploy.py, scripts/cloud-deploy.sh, Cline) fell through to an
interactive prompt nobody could answer. The sipp-deployer service-account key
has no session policy, so deploy.py prefers it (owner decision 2026-10-19,
docs/internal/DECISIONS.md).

Pinned here:
  - with a valid key, _ensure_gcp_auth never probes or prompts for the
    personal credentials, and points gcloud + Pulumi/google-auth at the key;
  - an inherited CLOUDSDK_AUTH_ACCESS_TOKEN is dropped (it outranks the
    credential file in gcloud, so leaving it would silently keep the old
    identity);
  - `--action reauth` refreshes the OPERATOR's credentials, never the key;
  - a key that cannot mint a token falls back rather than failing mid-deploy;
  - deploy.py and scripts/cloud-deploy.sh resolve the key by the same rule.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy.py"
WRAPPER = ROOT / "scripts" / "cloud-deploy.sh"

_ENV = ("SIPP_DEPLOYER_KEY_FILE", "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
        "GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_AUTH_ACCESS_TOKEN")


@pytest.fixture
def dep(monkeypatch):
    for var in _ENV:
        monkeypatch.delenv(var, raising=False)
    spec = importlib.util.spec_from_file_location("deploy_key_under_test", DEPLOY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop(spec.name, None)
    # _use_deployer_key writes os.environ directly; monkeypatch only restores
    # what it set itself.
    for var in _ENV:
        os.environ.pop(var, None)


def _key(tmp_path, kind="service_account", mode=0o600):
    p = tmp_path / "deployer.json"
    p.write_text(json.dumps({"type": kind}))
    p.chmod(mode)
    return p


class _SACreds:
    service_account_email = "deployer@example.iam.gserviceaccount.com"

    def __init__(self, fail=False):
        self._fail = fail

    def refresh(self, _request):
        if self._fail:
            raise RuntimeError("invalid_grant: key disabled")


def _sa_loader(monkeypatch, fail=False):
    from google.oauth2 import service_account
    monkeypatch.setattr(
        service_account.Credentials, "from_service_account_file",
        classmethod(lambda cls, path, **kw: _SACreds(fail=fail)))


def _forbid_personal_path(dep, monkeypatch):
    def _boom(*a, **k):
        raise AssertionError(
            "with a valid deployer key, no personal-credential probe or "
            "interactive login may run")
    monkeypatch.setattr(dep.subprocess, "run", _boom)
    monkeypatch.setattr(dep, "_refuse_reauth_without_tty", _boom)


def test_valid_key_skips_personal_credentials_entirely(dep, monkeypatch, tmp_path):
    key = _key(tmp_path)
    monkeypatch.setenv("SIPP_DEPLOYER_KEY_FILE", str(key))
    _sa_loader(monkeypatch)
    _forbid_personal_path(dep, monkeypatch)

    dep._ensure_gcp_auth()

    assert os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] == str(key)
    assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == str(key)
    assert dep._CLI_TOKEN_FROM_ADC is False


def test_an_inherited_access_token_is_dropped(dep, monkeypatch, tmp_path):
    """cloud-deploy.sh's old bridge exported one; gcloud would prefer it."""
    monkeypatch.setenv("SIPP_DEPLOYER_KEY_FILE", str(_key(tmp_path)))
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "stale-personal-token")
    _sa_loader(monkeypatch)
    dep._CLI_TOKEN_FROM_ADC = True
    _forbid_personal_path(dep, monkeypatch)

    dep._ensure_gcp_auth()

    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in os.environ
    assert dep._CLI_TOKEN_FROM_ADC is False, \
        "the ADC re-mint must stop, or run() would put the token back"


def test_a_key_that_cannot_mint_falls_back(dep, monkeypatch, tmp_path):
    monkeypatch.setenv("SIPP_DEPLOYER_KEY_FILE", str(_key(tmp_path)))
    _sa_loader(monkeypatch, fail=True)
    probed = []

    import google.auth

    class _Adc:
        token, expiry = "adc", None

        def refresh(self, _r):
            pass
    monkeypatch.setattr(google.auth, "default", lambda **kw: (_Adc(), "p"))
    monkeypatch.setattr(dep.subprocess, "run",
                        lambda cmd, **k: probed.append(cmd)
                        or subprocess.CompletedProcess(cmd, 0))

    dep._ensure_gcp_auth()

    assert probed, "a broken key must fall back to the personal credentials"
    assert "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" not in os.environ


def test_reauth_action_never_answers_with_the_key(dep, monkeypatch, tmp_path):
    """`--action reauth` exists to refresh the operator's own login."""
    monkeypatch.setenv("SIPP_DEPLOYER_KEY_FILE", str(_key(tmp_path)))
    _sa_loader(monkeypatch)
    seen = []
    monkeypatch.setattr(dep, "_ensure_gcp_auth",
                        lambda **kw: seen.append(kw))
    dep.action_reauth("acme", "gcp")
    assert seen == [{"allow_deployer_key": False}]


def test_user_probe_ignores_the_credential_file_override(dep, monkeypatch):
    """Under the override gcloud answers as the service account, so the
    personal-token probe would report a reauth-blocked login as healthy."""
    monkeypatch.setenv("SIPP_DEPLOYER_KEY_FILE", "")
    monkeypatch.setenv("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", "/some/key.json")
    import google.auth

    class _Adc:
        token, expiry = "adc", None

        def refresh(self, _r):
            pass
    monkeypatch.setattr(google.auth, "default", lambda **kw: (_Adc(), "p"))
    seen = {}

    def _fake(cmd, **kw):
        if cmd[:3] == ["gcloud", "auth", "print-access-token"]:
            seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(dep.subprocess, "run", _fake)

    dep._ensure_gcp_auth()

    assert "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" not in seen["env"]


@pytest.mark.parametrize("value, expect", [
    (None, "default"),          # unset → credentials/gcp-deployer-key.json
    ("", None),                 # explicit opt-out
    ("   ", None),
    ("named", "named"),         # explicit path
    ("missing", None),          # explicit but absent → fall back (warned)
    ("notsa", None),            # not a service-account key
])
def test_python_and_shell_resolve_the_key_the_same_way(
        dep, monkeypatch, tmp_path, value, expect):
    """Two implementations of one rule (bash cannot import deploy.py), so the
    rule is pinned on both. Each is run against the same fake repo root."""
    repo = tmp_path / "repo"
    (repo / "credentials").mkdir(parents=True)
    (repo / "credentials" / "gcp-deployer-key.json").write_text(
        json.dumps({"type": "service_account"}))
    (repo / "named.json").write_text(json.dumps({"type": "service_account"}))
    (repo / "notsa.json").write_text(json.dumps({"type": "authorized_user"}))
    arg = {"named": "named.json", "missing": "missing.json",
           "notsa": "notsa.json"}.get(value, value)
    want = {"default": repo / "credentials" / "gcp-deployer-key.json",
            "named": repo / "named.json"}.get(expect)

    # Python
    monkeypatch.setattr(dep, "ROOT", repo)
    if arg is None:
        monkeypatch.delenv("SIPP_DEPLOYER_KEY_FILE", raising=False)
    else:
        monkeypatch.setenv("SIPP_DEPLOYER_KEY_FILE", arg)
    assert dep._deployer_key_path() == want

    # Shell — the function extracted from the script and run in isolation.
    body = subprocess.run(
        ["awk", r"/^deployer_key_path\(\) \{/{f=1} f{print} f&&/^\}$/{exit}",
         str(WRAPPER)], capture_output=True, text=True, check=True).stdout
    assert body.startswith("deployer_key_path() {")
    env = {k: v for k, v in os.environ.items() if k != "SIPP_DEPLOYER_KEY_FILE"}
    if arg is not None:
        env["SIPP_DEPLOYER_KEY_FILE"] = arg
    r = subprocess.run(
        ["bash", "-c", f'REPO_DIR="{repo}"\n{body}\ndeployer_key_path'],
        capture_output=True, text=True, env=env, timeout=30)
    got = Path(r.stdout.strip()) if r.returncode == 0 else None
    assert got == want


def test_wrapper_prefers_the_key_over_the_adc_bridge():
    """refresh_cli_token must try the key before minting an ADC token, and
    must unset the access token when it does (it outranks the file)."""
    src = WRAPPER.read_text(encoding="utf-8")
    start = src.index("refresh_cli_token() {")
    fn = src[start:src.index("\n}\n", start)]
    assert fn.index("deployer_key_path") < fn.index("application-default"), \
        "the deployer key must be tried before the ADC bridge"
    assert "unset CLOUDSDK_AUTH_ACCESS_TOKEN" in fn
    assert "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE" in fn
    assert "GOOGLE_APPLICATION_CREDENTIALS" in fn
