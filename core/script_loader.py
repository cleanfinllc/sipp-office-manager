"""Load a hyphen-named script file as a module.

Agent scripts are named ``llm-helper.py`` / ``6-vendor-reports.py`` — not valid
module names — so ``import llm_helper`` can never work. Three O&M scripts did
exactly that inside ``try: ... except ImportError: _LLM_OK = False``, so the
"graceful fallback" was the ONLY path: the LLM tiers of site resolution, reply
analysis and subject parsing had never once run in production, and nothing said
so. This module loads by path, caches, and says which path is active.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import structlog

logger = structlog.get_logger(__name__)


def load_script(path: str | Path, name: str | None = None) -> ModuleType:
    """Import the file at ``path`` as module ``name`` (default: the stem with
    ``-`` turned into ``_``). Cached in ``sys.modules``; raises on failure."""
    p = Path(path)
    modname = name or p.stem.replace("-", "_")
    if modname in sys.modules:
        return sys.modules[modname]
    spec = importlib.util.spec_from_file_location(modname, p)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load script {p}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(modname, None)
        raise
    return mod


def try_load_script(path: str | Path, name: str | None = None, *, what: str = "") -> ModuleType | None:
    """Like :func:`load_script` but returns None on failure — and LOGS which
    path is active, once per call site, so a silent fallback is never silent."""
    label = what or Path(path).name
    try:
        mod = load_script(path, name)
    except Exception as exc:
        logger.warning("optional_module_unavailable", module=label,
                       error=f"{type(exc).__name__}: {exc}", fallback="keyword/regex path")
        return None
    logger.info("optional_module_loaded", module=label)
    return mod
