"""AzureSecretsProvider — reads and writes secrets via Azure Key Vault."""
from __future__ import annotations

import json
import os

from .base import SecretsProvider

class AzureSecretsProvider(SecretsProvider):
    """Concrete SecretsProvider backed by Azure Key Vault.

    Authentication uses the DefaultAzureCredential chain (user-assigned
    managed identity in Container Apps / Jobs, `az login` locally). Lazy-imports
    azure-identity + azure-keyvault-secrets so the rest of the codebase can
    import this module even when those packages are not installed (non-Azure
    deployments).
    """

    def __init__(self, vault_name: str | None = None) -> None:
        self._vault_name = vault_name or os.environ.get("AZURE_KEY_VAULT_NAME")
        self._client = None

    # ── internal ─────────────────────────────────────────────────────────────

    @staticmethod
    def _kv_name(key: str) -> str:
        # Key Vault secret names allow only [a-zA-Z0-9-]; translate '_' -> '-'.
        return key.replace("_", "-")

    def _get_client(self):
        if self._client is None:
            try:
                from azure.identity import DefaultAzureCredential
                from azure.keyvault.secrets import SecretClient
            except ImportError as exc:
                raise ImportError(
                    "azure-identity / azure-keyvault-secrets not installed. "
                    "Run: pip install azure-identity azure-keyvault-secrets"
                ) from exc
            if not self._vault_name:
                raise ValueError("AZURE_KEY_VAULT_NAME is not set")
            self._client = SecretClient(
                vault_url=f"https://{self._vault_name}.vault.azure.net",
                credential=DefaultAzureCredential(),
            )
        return self._client

    # ── SecretsProvider interface ─────────────────────────────────────────────

    def get(self, key: str) -> str | None:
        """Return secret value as string, or None if not found."""
        client = self._get_client()
        try:
            secret = client.get_secret(self._kv_name(key))
            return secret.value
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
        """Create or update a secret."""
        client = self._get_client()
        client.set_secret(self._kv_name(key), value)
