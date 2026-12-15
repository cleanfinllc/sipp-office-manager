"""
Context management for SIPP office manager.

Provides a frozen dataclass (SippContext) holding all provider instances,
with a global singleton pattern via get_context().
"""

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.providers.llm.base import LLMProvider
    from core.providers.database.base import DatabaseProvider
    from core.providers.storage.base import FileStore
    from core.providers.secrets.base import SecretsProvider
    from core.providers.scheduler.base import SchedulerProvider

@dataclass(frozen=True)
class SippContext:
    """
    Frozen dataclass holding all provider instances.
    
    Once created via init_context(), the context is immutable.
    This prevents accidental state mutations across the application.
    """
    environment: str  # 'local' or 'cloud'
    llm: 'LLMProvider'
    database: 'DatabaseProvider'
    storage: 'FileStore'
    secrets: 'SecretsProvider'
    scheduler: 'SchedulerProvider'
    config_dir: str = field(default_factory=lambda: os.environ.get('BUSINESS_CONFIG_DIR', 'config'))

# Global context singleton (initialized at application startup)
_context: SippContext | None = None

def init_context(
    environment: str = 'local',
    llm_provider: 'LLMProvider' | None = None,
    database_provider: 'DatabaseProvider' | None = None,
    storage_provider: 'FileStore' | None = None,
    secrets_provider: 'SecretsProvider' | None = None,
    scheduler_provider: 'SchedulerProvider' | None = None,
    config_dir: str | None = None,
) -> SippContext:
    """
    Initialize the global SippContext singleton.
    
    This must be called once at application startup before any other code
    calls get_context(). The factory pattern (in provider_factory.py) builds
    the providers based on environment (local vs cloud).
    
    Args:
        environment: 'local' or 'cloud'
        llm_provider: LLMProvider instance (GeminiLLMProvider or custom implementation)
        database_provider: DatabaseProvider instance (SQLiteDBProvider or CloudSQLProvider)
        storage_provider: FileStore instance (GDriveFileStore, GCSFileStore, or S3FileStore)
        secrets_provider: SecretsProvider instance (EnvSecretsProvider or GCPSecretsProvider)
        scheduler_provider: SchedulerProvider instance (APSchedulerProvider or CloudSchedulerProvider)
        config_dir: Path to config directory (defaults to BUSINESS_CONFIG_DIR env var)
    
    Returns:
        The initialized SippContext instance
    
    Raises:
        RuntimeError: If context is already initialized (idempotency check)
    """
    global _context
    
    if _context is not None:
        raise RuntimeError("SippContext is already initialized. Call get_context() instead.")
    
    # Import here to avoid circular dependency
    # In P0-2, we'll add:
    # from core.providers.provider_factory import build_providers
    # providers = build_providers(environment)
    
    if config_dir is None:
        config_dir = os.environ.get('BUSINESS_CONFIG_DIR', 'config')
    
    # In P0-2, this will be replaced with provider_factory.build_providers()
    # For now, we'll construct with passed-in providers
    if llm_provider is None:
        raise ValueError("llm_provider is required")
    if database_provider is None:
        raise ValueError("database_provider is required")
    if storage_provider is None:
        raise ValueError("storage_provider is required")
    if secrets_provider is None:
        raise ValueError("secrets_provider is required")
    if scheduler_provider is None:
        raise ValueError("scheduler_provider is required")
    
    _context = SippContext(
        environment=environment,
        llm=llm_provider,
        database=database_provider,
        storage=storage_provider,
        secrets=secrets_provider,
        scheduler=scheduler_provider,
        config_dir=config_dir,
    )
    
    return _context

def get_context() -> SippContext:
    """
    Get the global SippContext singleton.
    
    Returns:
        The initialized SippContext instance
    
    Raises:
        RuntimeError: If called before init_context()
    """
    global _context
    
    if _context is None:
        raise RuntimeError(
            "SippContext not initialized. Call init_context() at application startup first. "
            "Example: init_context(environment='local', ...)"
        )
    
    return _context