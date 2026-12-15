"""Every secret core/ writes back must carry roles/secretmanager.secretVersionAdder.

A write-back has three legs in three files nobody edits together:

  1. the provider rotates the token (Intuit, Enphase, Tesla, PowerTrack all
     rotate the refresh token on every use),
  2. a module under ``core/`` adds a new Secret Manager version, and
  3. ``infra/gcp/__main__.py`` grants the runner SA ``secretVersionAdder`` on
     that secret — ``secretAccessor`` alone can read but not add a version.

``qbo-creds`` shipped with legs 1 and 2 (4f16489) and not leg 3, so AR-checker
run #1289 logged ``403 Permission 'secretmanager.versions.add' denied`` and
kept its rotated refresh token only inside a container about to be destroyed.
Write-back is deliberately fire-and-forget, so the run that loses the token
PASSES; the next one fails with ``invalid_grant``, one step removed from the
cause. That is the same shape as the entrypoint/secret-path invariant in
CLAUDE.md, and it gets the same treatment: mechanical, not reviewed by eye.

The guard DERIVES the writers by walking ``core/`` for modules that add a
secret version, so a fourth rotating credential cannot be added without either
appearing here or deliberately editing this file.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GCP_PROGRAM = ROOT / "infra" / "gcp" / "__main__.py"
CORE = ROOT / "core"

# Calls that put a new version of a secret into the platform secret store.
_WRITE_BACK_CALLS = {"add_secret_version", "_write_token_to_secret_manager"}

# core/providers/secrets/*.py implement the generic SecretsProvider.set()
# interface: they write whatever name a CALLER passes, and hold no secret name
# of their own, so they contribute no literal to derive. Their callers are the
# modules this guard already walks.
_GENERIC_BACKENDS = {"core/providers/secrets"}


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "literal"`` assignments."""
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    out[tgt.id] = node.value.value
    return out


def _writes_a_secret_version(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
        if name in _WRITE_BACK_CALLS:
            return True
    return False


def _derive_written_secret_names() -> dict[str, str]:
    """{secret name -> module that writes it}, derived from core/."""
    found: dict[str, str] = {}
    for path in sorted(CORE.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if any(rel.startswith(g) for g in _GENERIC_BACKENDS):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if not _writes_a_secret_version(tree):
            continue
        for const, value in _module_constants(tree).items():
            if "SECRET_NAME" in const:
                found[value] = rel
    return found


def _string_collections(tree: ast.Module) -> dict[str, list[str]]:
    """Module-level list/set literals of strings, resolving ``*OTHER`` splats."""
    out: dict[str, list[str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, (ast.List, ast.Set)):
            continue
        values: list[str] = []
        for elt in node.value.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                values.append(elt.value)
            elif isinstance(elt, ast.Starred) and isinstance(elt.value, ast.Name):
                values.extend(out.get(elt.value.id, []))
        for tgt in node.targets:
            if isinstance(tgt, ast.Name):
                out[tgt.id] = values
    return out


def _gcp_program() -> tuple[set[str], set[str]]:
    """(_SECRET_NAMES, _ROTATING_SECRETS) parsed from the Pulumi program.

    Parsed, never imported — importing a Pulumi program runs it.
    """
    collections = _string_collections(ast.parse(GCP_PROGRAM.read_text(encoding="utf-8")))
    return set(collections["_SECRET_NAMES"]), set(collections["_ROTATING_SECRETS"])


def test_every_secret_core_writes_back_has_version_add():
    """The invariant AR run #1289 violated."""
    declared, rotating = _gcp_program()
    written = _derive_written_secret_names()
    assert written, "derived no write-back secret names — the walker is broken"

    missing = {name: mod for name, mod in written.items() if name not in rotating}
    assert not missing, (
        "these secrets are rewritten at run time but the runner SA holds only "
        "roles/secretmanager.secretAccessor, so every rotation 403s on "
        "secretmanager.versions.add and the new refresh token dies with the "
        "container: "
        + ", ".join(f"{n} (written by {m})" for n, m in sorted(missing.items()))
        + " — add each to _ROTATING_SECRETS in infra/gcp/__main__.py"
    )
    undeclared = sorted(n for n in written if n not in declared)
    assert not undeclared, (
        f"written by core/ but never declared in _SECRET_NAMES: {undeclared}"
    )


def test_mcp_token_secrets_are_rotating():
    """core/mcp_oauth.py builds its name at run time (mcp-<server>-tokens), so
    no literal exists to derive — cover the shape instead."""
    declared, rotating = _gcp_program()
    mcp = {n for n in declared if re.fullmatch(r"mcp-.+-tokens", n)}
    assert mcp, "no mcp-*-tokens secret declared — has token_secret_name changed?"
    assert mcp <= rotating, (
        f"mcp_oauth.py rewrites these on every silent refresh: {sorted(mcp - rotating)}"
    )


def test_rotating_set_holds_no_unknown_name():
    """A typo here grants version-add to nothing and reads as working wiring."""
    declared, rotating = _gcp_program()
    assert rotating <= declared, (
        f"_ROTATING_SECRETS names secrets absent from _SECRET_NAMES: "
        f"{sorted(rotating - declared)}"
    )


def test_the_grant_is_wired_to_the_rotating_set():
    """Membership must actually gate a secretVersionAdder binding — the set
    could be correct and bind nothing."""
    src = GCP_PROGRAM.read_text(encoding="utf-8")
    assert "roles/secretmanager.secretVersionAdder" in src
    gate = re.search(r"if\s+_sname\s+in\s+_ROTATING_SECRETS\s*:(.+?)\n\n", src, re.S)
    assert gate, "_ROTATING_SECRETS no longer gates a per-secret IAM binding"
    assert "secretVersionAdder" in gate.group(1), (
        "the _ROTATING_SECRETS branch grants something other than version-add"
    )
