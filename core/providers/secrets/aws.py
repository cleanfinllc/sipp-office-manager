"""AWSSecretsProvider — reads and writes secrets via AWS Secrets Manager."""
from __future__ import annotations

import json

from .base import SecretsProvider

class AWSSecretsProvider(SecretsProvider):
    """Concrete SecretsProvider backed by AWS Secrets Manager.

    Authentication uses boto3 default credential chain: instance profile
    (Lambda/ECS/EC2), environment variables (AWS_ACCESS_KEY_ID /
    AWS_SECRET_ACCESS_KEY), or ~/.aws/credentials. No explicit credentials
    in code.

    Lazy-imports boto3 so the rest of the codebase can import this module
    even when boto3 is not installed (non-AWS deployments).
    """

    def __init__(self, region: str | None = None) -> None:
        import os
        self._region = region or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
        self._client = None

    # ── internal ─────────────────────────────────────────────────────────────

    def _get_client(self):
        if self._client is None:
            try:
                import boto3
            except ImportError as exc:
                raise ImportError(
                    "boto3 not installed. Run: pip install boto3"
                ) from exc
            self._client = boto3.client("secretsmanager", region_name=self._region)
        return self._client

    # ── SecretsProvider interface ─────────────────────────────────────────────

    def get(self, key: str) -> str | None:
        """Return secret value as string, or None if not found."""
        client = self._get_client()
        try:
            resp = client.get_secret_value(SecretId=key)
            return resp.get("SecretString")
        except client.exceptions.ResourceNotFoundException:
            return None
        except Exception:
            return None

    def get_json(self, key: str) -> dict | None:
        """Return secret value parsed as JSON, or None if not found."""
        raw = self.get(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Secret '{key}' is not valid JSON: {exc}") from exc

    def set(self, key: str, value: str) -> None:
        """Create or update a secret. Creates a new version if the secret exists."""
        client = self._get_client()
        try:
            client.put_secret_value(SecretId=key, SecretString=value)
        except client.exceptions.ResourceNotFoundException:
            client.create_secret(Name=key, SecretString=value)