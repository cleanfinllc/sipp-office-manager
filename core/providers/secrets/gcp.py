"""GCPSecretsProvider — reads and writes secrets via GCP Secret Manager."""
from __future__ import annotations

import json

from .base import SecretsProvider

class GCPSecretsProvider(SecretsProvider):
    """Concrete SecretsProvider backed by GCP Secret Manager.

    Lazy-imports google-cloud-secret-manager so the rest of the codebase
    can import this module even when the package is not installed (local dev
    without GCP credentials can fall back to EnvSecretsProvider instead).
    """

    def __init__(self, project_id: str) -> None:
        self._project_id = project_id
        self._client = None

    # ── internal ─────────────────────────────────────────────────────────────

    def _get_client(self):
        if self._client is None:
            try:
                from google.cloud import secretmanager
            except ImportError as exc:
                raise ImportError(
                    "google-cloud-secret-manager not installed. "
                    "Run: pip install google-cloud-secret-manager"
                ) from exc
            self._client = secretmanager.SecretManagerServiceClient()
        return self._client

    def _version_name(self, key: str) -> str:
        return f"projects/{self._project_id}/secrets/{key}/versions/latest"

    def _secret_name(self, key: str) -> str:
        return f"projects/{self._project_id}/secrets/{key}"

    # ── SecretsProvider interface ─────────────────────────────────────────────

    def get(self, key: str) -> str:
        client = self._get_client()
        response = client.access_secret_version(request={"name": self._version_name(key)})
        return response.payload.data.decode("utf-8")

    def get_json(self, key: str) -> dict:
        raw = self.get(key)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Secret '{key}' is not valid JSON: {exc}") from exc

    def set(self, key: str, value: str) -> None:
        client = self._get_client()
        payload = value.encode("utf-8")
        client.add_secret_version(
            request={
                "parent": self._secret_name(key),
                "payload": {"data": payload},
            }
        )
