"""No `shell=True` in repository Python (ISO 27001 A.14.2.5 / secure coding).

`subprocess.run(..., shell=True)` invokes a shell to parse the command string;
combined with any future string interpolation it becomes an OS command-injection
sink. The two DB helper scripts that used it (static commands) were converted to
list argv. This guards the whole first-party tree against reintroducing it.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]

# First-party trees only — skip vendored SDKs, virtualenvs, caches.
_INCLUDE = ("core", "dashboard", "scripts", "modules", "mcp_servers", "db", "agents")
_SKIP_PARTS = {"__pycache__", ".venv", "node_modules", "site-packages", "sdks"}

_SHELL_TRUE = re.compile(r"shell\s*=\s*True")


def _iter_py():
    for top in _INCLUDE:
        base = ROOT / top
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            if _SKIP_PARTS.intersection(path.parts):
                continue
            yield path
    for path in ROOT.glob("*.py"):
        yield path


def test_no_shell_true_anywhere_in_first_party_code():
    offenders = []
    for path in _iter_py():
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _SHELL_TRUE.search(text):
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"shell=True found in: {offenders}"
