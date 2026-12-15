"""Unit tests for AzureSecretsProvider and the factory's azure branch."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from core.providers.secrets.azure import AzureSecretsProvider
from core.providers.secrets.factory import get_secrets_provider


class _FakeSecret:
    def __init__(self, value: str) -> None:
        self.value = value


@pytest.fixture
def provider():
    client = MagicMock()
    p = AzureSecretsProvider(vault_name="test-vault")
    p._client = client  # bypass the lazy azure SDK import
    return p, client


def test_kv_name_translates_underscores():
    # Key Vault names allow only [a-zA-Z0-9-].
    assert AzureSecretsProvider()._kv_name("a_b_c") == "a-b-c"


def test_get_returns_value(provider):
    p, client = provider
    client.get_secret.return_value = _FakeSecret("myvalue")
    assert p.get("token-om") == "myvalue"
    client.get_secret.assert_called_once_with("token-om")


def test_get_returns_none_on_error(provider):
    p, client = provider
    client.get_secret.side_effect = Exception("boom")
    assert p.get("missing") is None


def test_get_json_parses_dict(provider):
    p, client = provider
    client.get_secret.return_value = _FakeSecret(json.dumps({"key": "val"}))
    assert p.get_json("json-secret") == {"key": "val"}


def test_get_json_returns_none_when_missing(provider):
    p, client = provider
    client.get_secret.side_effect = Exception("not found")
    assert p.get_json("missing") is None


def test_get_json_raises_on_bad_json(provider):
    p, client = provider
    client.get_secret.return_value = _FakeSecret("not-json")
    with pytest.raises(ValueError):
        p.get_json("bad-secret")


def test_set_calls_set_secret_with_translated_name(provider):
    p, client = provider
    p.set("token_ar", "newvalue")
    client.set_secret.assert_called_once_with("token-ar", "newvalue")


# ── factory selection ────────────────────────────────────────────────────────


def test_factory_selects_azure_on_backend(monkeypatch):
    monkeypatch.setenv("SECRETS_BACKEND", "azure")
    monkeypatch.delenv("AZURE_KEY_VAULT_NAME", raising=False)
    assert isinstance(get_secrets_provider(), AzureSecretsProvider)


def test_factory_selects_azure_on_kv_env(monkeypatch):
    monkeypatch.delenv("SECRETS_BACKEND", raising=False)
    monkeypatch.setenv("AZURE_KEY_VAULT_NAME", "myvault")
    assert isinstance(get_secrets_provider(), AzureSecretsProvider)


def test_factory_env_fallback_when_no_cloud_env(monkeypatch):
    monkeypatch.delenv("SECRETS_BACKEND", raising=False)
    monkeypatch.delenv("AZURE_KEY_VAULT_NAME", raising=False)
    monkeypatch.delenv("PROJECT_ID", raising=False)
    from core.providers.secrets.env import EnvSecretsProvider
    assert isinstance(get_secrets_provider(), EnvSecretsProvider)
