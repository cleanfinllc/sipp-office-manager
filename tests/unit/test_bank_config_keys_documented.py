"""Every bank-config key that governs skipping must be documented in the docstring.

The keys live only in a gitignored tenant file (`config/local/modules/
bank-downloader/bank-config.json`) and in the script's own module docstring, so a
new one is invisible to a reviewer and to CI. `manual_steps` was added without
any guard; this derives the list from the script's AST — its `.get("<key>")`
calls filtered to the skipping prefixes — and asserts each appears in the module
docstring. Do not hand-write the list: a hand-written one is exactly what drifts.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "modules" / "bank-downloader" / "scripts" / "download-statements.py"

# The name prefixes that mark a bank-config key as governing a skip.
SKIP_PREFIXES = ("manual_", "disabled", "skip_auto")


def _tree() -> ast.AST:
    return ast.parse(SCRIPT.read_text(encoding="utf-8"))


def _docstring() -> str:
    return ast.get_docstring(_tree()) or ""


def _skipping_keys() -> set[str]:
    """Constant keys passed to any ``.get("<key>")`` whose name is a skip key."""
    keys: set[str] = set()
    for node in ast.walk(_tree()):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            key = node.args[0].value
            if key.startswith(SKIP_PREFIXES):
                keys.add(key)
    return keys


def test_the_derivation_found_the_known_keys():
    """A parse that silently returns nothing would make the check below vacuous."""
    keys = _skipping_keys()
    assert {"manual_only", "manual_only_reason", "manual_steps",
            "disabled", "skip_auto"} <= keys, keys


def test_every_skipping_key_is_documented():
    doc = _docstring()
    undocumented = sorted(k for k in _skipping_keys() if k not in doc)
    assert not undocumented, (
        f"bank-config skipping keys absent from the module docstring: {undocumented}"
    )


# ── The tracked example must carry every key the script reads ───────────────
#
# tests/unit load the script against modules/bank-downloader/bank-config.example.json
# (conftest.download_statements_loader), so a key the script starts reading
# that the example lacks is invisible until a clean clone runs the suite.

EXAMPLE = ROOT / "modules" / "bank-downloader" / "bank-config.example.json"


def test_the_example_config_has_every_bank_and_every_skipping_key():
    import json
    cfg = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    assert set(cfg["banks"]) == {"bank_1", "bank_2", "bank_3", "bank_4"}
    for key, bank in cfg["banks"].items():
        for required in ("name", "login_url", "accounts_to_download"):
            assert required in bank, f"{key} lacks {required}"
    text = EXAMPLE.read_text(encoding="utf-8")
    missing = sorted(k for k in _skipping_keys() if f'"{k}"' not in text and k not in text)
    assert not missing, (
        f"bank-config.example.json does not mention {missing}; add each key the "
        "script reads (a CHANGE_ME value or the _note is enough)"
    )
