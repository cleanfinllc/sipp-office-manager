"""Unit tests for AWSSecretsProvider — uses mocked boto3."""
from unittest.mock import MagicMock, patch

import pytest

from core.providers.secrets.aws import AWSSecretsProvider


@pytest.fixture
def provider():
    with patch("boto3.client") as mock_boto:
        mock_client = MagicMock()
        mock_boto.return_value = mock_client
        p = AWSSecretsProvider(region="us-east-1")
        p._client = mock_client
        yield p, mock_client


def test_get_returns_value(provider):
    p, client = provider
    client.get_secret_value.return_value = {"SecretString": "myvalue"}
    assert p.get("my-secret") == "myvalue"


def test_get_returns_none_on_not_found(provider):
    p, client = provider
    client.exceptions.ResourceNotFoundException = Exception
    client.get_secret_value.side_effect = Exception("not found")
    assert p.get("missing") is None


def test_get_json_parses_dict(provider):
    p, client = provider
    client.get_secret_value.return_value = {"SecretString": '{"key": "val"}'}
    result = p.get_json("json-secret")
    assert result == {"key": "val"}


def test_get_json_returns_none_when_missing(provider):
    p, client = provider
    client.exceptions.ResourceNotFoundException = Exception
    client.get_secret_value.side_effect = Exception("not found")
    assert p.get_json("missing") is None


def test_get_json_raises_on_bad_json(provider):
    p, client = provider
    client.get_secret_value.return_value = {"SecretString": "not-json"}
    with pytest.raises(ValueError):
        p.get_json("bad-secret")


def test_set_calls_put_secret_value(provider):
    p, client = provider
    p.set("my-secret", "newvalue")
    client.put_secret_value.assert_called_once_with(
        SecretId="my-secret", SecretString="newvalue"
    )


def test_set_creates_when_not_exists(provider):
    p, client = provider
    client.exceptions.ResourceNotFoundException = type("RNF", (Exception,), {})
    client.put_secret_value.side_effect = client.exceptions.ResourceNotFoundException("not found")
    p.set("new-secret", "value")
    client.create_secret.assert_called_once_with(Name="new-secret", SecretString="value")