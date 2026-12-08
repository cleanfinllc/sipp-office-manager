"""
Central configuration loader for Office Manager.

All modules read their company-specific settings through this module,
so that no business data (company name, admin email, bank details, etc.)
is hardcoded in any script.

Usage:
    from core.config_loader import get_config
    company = get_config("company-profile")
    print(company["company_name"])

Config files live in the project root ``config/`` directory.
If a requested config file does not exist, an empty dict is returned
with a warning (so scripts still work in a partially-configured state).
"""

import json
import warnings
from pathlib import Path
from typing import Any, Dict

# Project root = one level above core/
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"

_cache: Dict[str, Any] = {}

def get_config(name: str = None, reload: bool = False):
    """
    Load and return a named config file from the ``config/`` directory.

    When called with no args, returns a BusinessConfig object that combines
    company-profile and entities for backward-compatible attribute access.

    Args:
        name: Config file stem (without extension), e.g. "company-profile".
              When omitted, returns a BusinessConfig instance.
        reload: If True, bypass the in-memory cache and re-read from disk.

    Returns:
        dict parsed from the JSON file, or BusinessConfig when name is None.
    """
    if name is None:
        return BusinessConfig()

    if name in _cache and not reload:
        return _cache[name]

    # Three-tier config resolution:
    #   1. config/local/{name}.json  — tenant-specific real data (gitignored)
    #   2. config/{name}.json       — sanitized template (git-tracked)
    local_path = CONFIG_DIR / "local" / f"{name}.json"
    template_path = CONFIG_DIR / f"{name}.json"

    path = local_path if local_path.exists() else template_path

    if not path.exists():
        warnings.warn(
            f"Config file not found: {template_path} (or {local_path}) — returning empty dict. "
            f"Run setup wizard or create the file manually.",
            stacklevel=2,
        )
        _cache[name] = {}
        return _cache[name]

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        _cache[name] = data
        return data
    except json.JSONDecodeError as e:
        warnings.warn(f"Invalid JSON in {path}: {e} — returning empty dict.", stacklevel=2)
        _cache[name] = {}
        return _cache[name]

def config_path(name: str) -> Path:
    """Resolve a config file path with the same local-first rule as get_config().

    For modules that must read the file themselves (custom parsing, caching,
    mtime checks) instead of going through get_config(). Reading
    ``config/<name>`` directly is a bug: real tenant data lives in
    ``config/local/`` and the tracked copy holds only CHANGE_ME placeholders.

    Args:
        name: File name including extension, e.g. "portfolios.json".

    Returns:
        config/local/<name> when it exists, else config/<name>.
    """
    local_path = CONFIG_DIR / "local" / name
    return local_path if local_path.exists() else CONFIG_DIR / name


def module_config_path(module: str, name: str) -> Path:
    """Resolve a module-level config file, local copy first.

    Module configs holding business data (bank-config.json, ar-config.json,
    llc-email-config.json, vendor-contacts.json, site-to-llc.json, ...) live in
    ``config/local/modules/<module>/`` and are gitignored. The in-module path is
    kept as a fallback for deployments that predate the move.

    Args:
        module: Module directory name, e.g. "ar-checker".
        name: File name including extension, e.g. "ar-config.json".
    """
    local_path = CONFIG_DIR / "local" / "modules" / module / name
    return local_path if local_path.exists() else PROJECT_ROOT / "modules" / module / name


def save_config(name: str, data: dict) -> Path:
    """
    Write a config dict back to disk.

    Writes go to ``config/local/<name>.json`` (gitignored), NEVER the tracked
    ``config/<name>.json`` template. Reads resolve config/local/ first, so a
    write to the tracked directory would silently land tenant data in a
    git-tracked file; that was the pre-existing behaviour and is how real
    tenant data ends up committed. Creating config/local/ is safe here — it is
    gitignored by design.

    Args:
        name: Config file stem (e.g. "company-profile").
        data: Dictionary to serialize as JSON.

    Returns:
        Path to the written file (always under config/local/).
    """
    local_dir = CONFIG_DIR / "local"
    local_dir.mkdir(parents=True, exist_ok=True)
    path = local_dir / f"{name}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    _cache[name] = data
    return path

def tenant_project_id() -> str:
    """GCP project id for this deployment, read from config/tenant.json.

    Per-deployment identity (project, domain, folders) lives in
    config/tenant.json and must never be hardcoded in source. Call sites may
    still let $PROJECT_ID / $GOOGLE_CLOUD_PROJECT take precedence over this.
    """
    return get_config("tenant").get("gcp_project_id", "")

def list_configs() -> list[str]:
    """Return the stems of all .json files in the config directory."""
    if not CONFIG_DIR.exists():
        return []
    return [p.stem for p in CONFIG_DIR.glob("*.json")]

class BusinessConfig:
    """
    Backward-compatible config object returned by get_config() with no args.
    Merges company-profile.json fields onto self as attributes, and provides
    entity lookup via get_entity_by_name().
    """

    def __init__(self):
        profile = get_config("company-profile")
        for k, v in profile.items():
            if isinstance(k, str) and not k.startswith("_"):
                setattr(self, k, v)

        # Ensure fields used by om-manager scripts always exist
        if not hasattr(self, "admin_name"):
            self.admin_name = profile.get("admin_name", "")
        if not hasattr(self, "company_address"):
            self.company_address = profile.get("company_address", "")
        if not hasattr(self, "default_llc_name"):
            self.default_llc_name = profile.get("default_llc_name", "")

        entities_data = get_config("entities")
        self._entities: list = entities_data.get("entities", [])

    def get_entity_by_name(self, name: str) -> dict | None:
        """Return entity dict from entities.json matching legal_name or short_name."""
        if not name:
            return None
        name_lower = name.lower()
        for e in self._entities:
            if (e.get("legal_name", "").lower() == name_lower or
                    e.get("short_name", "").lower() == name_lower):
                return e
        return None

    def get(self, key: str, default=None):
        return getattr(self, key, default)