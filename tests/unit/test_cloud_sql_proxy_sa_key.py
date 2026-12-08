"""scripts/cloud-sql-proxy.py prefers the runner service-account key over the
operator's ADC, the way deploy.py prefers the deployer key.

The operator's ADC expires under the Workspace reauth policy; when it did on
2026-10-19 the launcher refused `start`/`status`/`query` with "token expired"
while the runner key it needs sat in credentials/ the whole time, and the proxy
stayed down. Pinned here: the resolution rule, the explicit-export guard, and
that `login` never answers with the key.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def px():
    spec = importlib.util.spec_from_file_location("_cloud_sql_proxy", ROOT / "scripts" / "cloud-sql-proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def clean_env(monkeypatch):
    for k in ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
              "CLOUDSDK_AUTH_ACCESS_TOKEN", "SIPP_PROXY_KEY_FILE"):
        monkeypatch.delenv(k, raising=False)


def _key(tmp_path, kind="service_account") -> Path:
    p = tmp_path / "key.json"
    p.write_text(json.dumps({"type": kind, "client_email": "x@y.iam.gserviceaccount.com"}))
    return p


def test_default_is_the_runner_key(px):
    assert px.DEFAULT_PROXY_KEY == "credentials/sipp-runner-key.json"


def test_explicit_key_is_exported_for_gcloud_binary_and_google_auth(px, clean_env, monkeypatch, tmp_path):
    k = _key(tmp_path)
    monkeypatch.setenv("SIPP_PROXY_KEY_FILE", str(k))
    monkeypatch.setenv("CLOUDSDK_AUTH_ACCESS_TOKEN", "cached-personal-token")
    import os
    assert px._prefer_service_account_key("start") == k
    assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == str(k)
    assert os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] == str(k)
    assert "CLOUDSDK_AUTH_ACCESS_TOKEN" not in os.environ, "a cached personal token would shadow the key"


def test_empty_env_opts_out(px, clean_env, monkeypatch):
    monkeypatch.setenv("SIPP_PROXY_KEY_FILE", "")
    import os
    assert px._prefer_service_account_key("start") is None
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in os.environ


def test_a_missing_or_non_sa_key_falls_back(px, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("SIPP_PROXY_KEY_FILE", str(tmp_path / "nope.json"))
    assert px._prefer_service_account_key("status") is None
    assert "does not exist" in capsys.readouterr().err
    monkeypatch.setenv("SIPP_PROXY_KEY_FILE", str(_key(tmp_path, kind="authorized_user")))
    assert px._prefer_service_account_key("status") is None
    assert "not a service-account key" in capsys.readouterr().err


def test_login_never_answers_with_the_key(px, clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("SIPP_PROXY_KEY_FILE", str(_key(tmp_path)))
    import os
    assert px._prefer_service_account_key("login") is None
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in os.environ


def test_an_operator_export_is_left_alone(px, clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv("SIPP_PROXY_KEY_FILE", str(_key(tmp_path)))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/operator/choice.json")
    import os
    assert px._prefer_service_account_key("start") is None
    assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == "/operator/choice.json"


def test_main_applies_the_key_before_any_credential_check(px):
    """The call must sit in main() ahead of the command dispatch, or `status`
    still probes the personal ADC first."""
    import inspect
    src = inspect.getsource(px.main)
    assert src.index("_prefer_service_account_key(args.command)") < src.index('args.command == "start"')
