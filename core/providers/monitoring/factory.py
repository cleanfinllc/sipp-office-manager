"""Factory for creating monitoring provider instances.

Pure registry lookup. This module deliberately does NOT read
``config/monitoring.json``: that file holds email-parsing patterns for the AE
alert parser (a name collision — see its ``_note``), and it never carried the
``default_provider`` / ``providers`` keys an earlier version of this factory
looked for, so the no-argument call path always raised. Configuration is
injected by the caller (kwargs) or, for env-configured adapters, by the
adapter's own ``from_env()`` classmethod.
"""
from __future__ import annotations

from typing import Optional

from core.providers.monitoring.base import MonitoringProvider


_PROVIDERS: dict[str, type[MonitoringProvider]] = {}


def register_provider(name: str, cls: type[MonitoringProvider]) -> None:
    """Register a monitoring provider class under a given name."""
    _PROVIDERS[name.lower()] = cls


def get_monitoring_provider(
    provider_name: Optional[str] = None,
    **provider_cfg,
) -> MonitoringProvider:
    """Return a configured MonitoringProvider instance.

    Args:
        provider_name: OEM name (e.g. 'alsoenergy', 'solaredge'). Required —
            there is no config-file default.
        **provider_cfg: Constructor kwargs for the adapter (credentials,
            timeouts). With no kwargs, adapters exposing ``from_env()`` are
            built from environment variables — which keeps the existing
            no-config callers (infra-check, tesla_setup, oem_adapter_ingest,
            run_storage_monitor) working unchanged.

    Raises:
        ValueError: If the provider name is missing or unknown.
    """
    name = (provider_name or "").lower()
    if not name:
        raise ValueError(
            "No monitoring provider specified. Pass provider_name explicitly "
            "(e.g. get_monitoring_provider('alsoenergy'))."
        )

    cls = _PROVIDERS.get(name)
    if cls is None:
        raise ValueError(
            f"Unknown monitoring provider '{name}'. "
            f"Registered: {list(_PROVIDERS.keys())}"
        )

    if not provider_cfg and hasattr(cls, "from_env"):
        return cls.from_env()
    return cls(**provider_cfg)


def list_registered_providers() -> list[str]:
    """Return names of all registered monitoring providers."""
    return sorted(_PROVIDERS.keys())
