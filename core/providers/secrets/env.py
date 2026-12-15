import os
from pathlib import Path
from .base import SecretsProvider

class EnvSecretsProvider(SecretsProvider):
    """Read secrets from environment variables (and optional .env file)."""

    def __init__(self, env_file: str = None):
        if env_file and Path(env_file).exists():
            for line in Path(env_file).read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    os.environ.setdefault(k.strip(), v.strip())

    def get(self, key: str) -> str | None:
        return os.environ.get(key)

    def get_json(self, key: str) -> dict | None:
        import json
        val = self.get(key)
        if val is None:
            return None
        try:
            return json.loads(val)
        except Exception:
            return None

    def set(self, key: str, value: str) -> None:
        os.environ[key] = value