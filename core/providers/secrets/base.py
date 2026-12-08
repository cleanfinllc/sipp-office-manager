"""
Abstract base class for secrets providers.

Defines contract for all secrets management implementations (environment variables, GCP Secret Manager).
"""

from abc import ABC, abstractmethod

class SecretsProvider(ABC):
    """
    Abstract base class for secrets providers.
    
    All concrete implementations (EnvSecretsProvider, GCPSecretsProvider) must
    implement these abstract methods.
    """

    @abstractmethod
    def get(self, key: str) -> str:
        """
        Get a secret value by key.
        
        Args:
            key: Secret key/name
        
        Returns:
            Secret value as string
        
        Raises:
            KeyError: If secret doesn't exist
        """
        pass

    @abstractmethod
    def get_json(self, key: str) -> dict:
        """
        Get a secret value and parse it as JSON.
        
        Useful for storing structured credentials (e.g., QBO OAuth tokens, bank credentials).
        
        Args:
            key: Secret key/name
        
        Returns:
            Parsed JSON data as dict
        
        Raises:
            KeyError: If secret doesn't exist
            ValueError: If secret is not valid JSON
        """
        pass

    @abstractmethod
    def set(self, key: str, value: str) -> None:
        """
        Set a secret value.
        
        Args:
            key: Secret key/name
            value: Secret value to store
        """
        pass

    def get_optional(self, key: str, default: str = "") -> str:
        """
        Get a secret value, returning default if not found.
        
        Concrete method built on get().
        
        Args:
            key: Secret key/name
            default: Default value if secret doesn't exist (default: "")
        
        Returns:
            Secret value or default
        """
        try:
            return self.get(key)
        except KeyError:
            return default