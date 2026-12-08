"""No source file may build a config path by hand.

`config/local/` holds the real tenant data; the tracked `config/` copy holds
CHANGE_ME placeholders, and `modules/<m>/<x>.json` mostly does not exist at all.
So hand-built paths fail in one of two ways:

  * loudly — `run-ap-checker.py` defaulted `--config` to
    `modules/ap-checker/ap-config.json` and the whole AP pipeline died with
    FileNotFoundError (run #949);
  * silently — `core/ae_analyst.py` opened `config/entities.json` directly and
    built its entity map out of "CHANGE_ME Solar LLC", losing every real entity
    name with no error at all. The silent kind is worse.

CLAUDE.md declared this class fixed repo-wide on 2026-07-29, but seven ap-checker
scripts, om-manager's smoke test, scheduler.py, office_manager.py and
ae_analyst.py were all still doing it. Hence this guard.

Use `config_loader.get_config` / `config_path` / `module_config_path`.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

SEARCH_DIRS = ("core", "modules", "dashboard", "scripts", "agents")
SEARCH_FILES = ("office_manager.py", "scheduler.py", "deploy.py")

# A tracked-config path assembled from path parts, e.g.
#   ROOT / "config" / "entities.json"      _ROOT / 'config' / 'llm.json'
#   ROOT / "config" / "local" / "entities.json"   (the gitignored real tenant data)
DIRECT_CONFIG_DIR = re.compile(
    r"""/\s*['"]config['"]\s*/\s*(?:['"]local['"]\s*/\s*)?['"][\w.-]+\.json['"]"""
    # ...and the os.path.join spelling, including an f-string filename, which is
    # how scripts/sync_finance_terms.py kept reading the sanitized templates
    # after the `/`-operator spellings were fixed:
    #   os.path.join(ROOT, "config", f"{name}.json")
    # `os` is often aliased (`import os as _o`), which defeated a literal
    # "os.path.join" match — the lender packager read the sanitized
    # entities.json through `_o.path.join(...)` while this guard passed.
    r"""|[\w.]*path\.join\([^)]*['"]config['"]\s*,\s*(?:['"]local['"]\s*,\s*)?f?['"][^'"]*\.json['"]"""
)

# A module config assembled from PROJECT_ROOT, e.g.
#   PROJECT_ROOT / "ap-config.json"        os.path.join(PROJECT_ROOT, "vendor-contacts.json")
DIRECT_MODULE_CONFIG = re.compile(
    r"""PROJECT_ROOT\s*/\s*['"][\w.-]+\.json['"]"""
    r"""|os\.path\.join\(\s*PROJECT_ROOT\s*,\s*['"][\w.-]+\.json['"]"""
    # ...and the same thing spelled with a parent-dir hop, which is how
    # step1_fetch/step4_file kept reaching for vendor-map.json after the
    # PROJECT_ROOT spellings were fixed:
    #   os.path.join(os.path.dirname(__file__), "..", "vendor-map.json")
    r"""|os\.path\.join\([^)]*['"]\.\.['"]\s*,\s*['"][\w.-]+\.json['"]"""
    r"""|__file__[^\n]*?\.\./[\w.-]+\.json"""
    # ...and a module's BASE_DIR / "bank-config.json" (WS11-10): cash-management
    # read its tenant bank config from the module directory, where only a
    # placeholder (or nothing) lives, and `config_root / "entities.json"` read
    # the tracked template, so a same-day re-run rendered unfetched LLCs as $0.00.
    r"""|BASE_DIR\s*/\s*['"][\w.-]*config[\w.-]*\.json['"]"""
    r"""|\bconfig_root\s*/\s*['"][\w.-]+\.json['"]"""
)

# An argparse default that resolves against the caller's CWD, e.g.
#   parser.add_argument("--config", default="ap-config.json")
RELATIVE_CONFIG_DEFAULT = re.compile(
    r"""add_argument\(\s*['"]--config['"][^)]*?default\s*=\s*['"][\w.-]+\.json['"]""",
    re.S,
)

# config_loader itself must build these paths — that is its whole job.
# local_overlay's SEED_FILE is deliberate too: it is the read-only seed that
# ships in tracked config/ and is mounted :ro in Docker, and the module resolves
# the *writable* store separately via MONITORING_TOKEN_STORE.
EXEMPT = {
    ROOT / "core" / "config_loader.py",
    ROOT / "core" / "providers" / "monitoring" / "local_overlay.py",
}


def _python_files() -> list[Path]:
    files: list[Path] = []
    for d in SEARCH_DIRS:
        files.extend(
            p for p in (ROOT / d).rglob("*.py")
            if "node_modules" not in p.parts and "__pycache__" not in p.parts
        )
    files.extend(ROOT / f for f in SEARCH_FILES if (ROOT / f).exists())
    return [p for p in files if p not in EXEMPT]


def _hits(pattern: re.Pattern) -> list[str]:
    found = []
    for path in _python_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for match in pattern.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            snippet = " ".join(match.group(0).split())
            found.append(f"{path.relative_to(ROOT)}:{line_no}: {snippet}")
    return sorted(found)


def test_no_direct_tracked_config_reads():
    """Use config_loader.get_config()/config_path() — never ROOT / 'config' / x.json."""
    hits = _hits(DIRECT_CONFIG_DIR)
    assert not hits, (
        "these read the tracked CHANGE_ME template instead of config/local/:\n  "
        + "\n  ".join(hits)
    )


def test_no_direct_module_config_reads():
    """Use config_loader.module_config_path() — never PROJECT_ROOT / x.json."""
    hits = _hits(DIRECT_MODULE_CONFIG)
    assert not hits, (
        "these open an in-module config path that tenant data has moved out of:\n  "
        + "\n  ".join(hits)
    )


def test_no_cwd_relative_config_defaults():
    """A bare filename default resolves against the caller's CWD, not the module."""
    hits = _hits(RELATIVE_CONFIG_DEFAULT)
    assert not hits, (
        "these --config defaults depend on the caller's working directory:\n  "
        + "\n  ".join(hits)
    )


@pytest.mark.parametrize("module,name", [
    ("ap-checker", "ap-config.json"),
    ("ap-checker", "vendor-map.json"),
])
def test_resolved_module_configs_exist(module, name):
    """The resolver must land on a file that is actually there."""
    from core.config_loader import module_config_path
    resolved = module_config_path(module, name)
    assert resolved.exists(), f"{module}/{name} resolves to a missing file: {resolved}"
