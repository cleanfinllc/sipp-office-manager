"""No secret-shaped file may reach a Docker image.

Every image from 2026-08-14 to 2026-11-12 carried an AWS access-key CSV,
``config/local/plaid-config.json`` and a Pulumi stack backup: ``.dockerignore``
excluded ``credentials/`` but not the secret files inside ``config/local/``,
which is baked on purpose because the cloud reads tenant config from it.

Three layers are pinned here:

1. the matcher reproduces Docker's ``.dockerignore`` semantics (``*`` is
   root-only, ``**`` crosses directories, a parent match excludes, ``!``
   re-includes, last match wins) — a gitignore-style reading would have said
   ``*.csv`` covered ``config/local/``;
2. the repo's ``.dockerignore`` excludes each known secret shape at the depth
   it actually lives, and still ships the tenant config the cloud needs;
3. the REAL build context — whatever ``config/local/`` holds on this machine —
   carries no secret shape. That is the check ``deploy.py`` runs before it
   builds.

The secret fixtures are synthetic and assembled at run time so this file
never holds a credential shape itself.
"""
from __future__ import annotations

import ast
from pathlib import Path

from core.build_context import (
    context_files, is_excluded, parse_dockerignore, scan_text, secret_findings)

ROOT = Path(__file__).resolve().parents[2]

_FAKE_KEY_ID = "AKIA" + "Z" * 15 + "Q"
_PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\nabc\n"


# ── 1. Docker semantics ──────────────────────────────────────────────────────

def _rules(*lines):
    return parse_dockerignore("\n".join(lines))


def test_a_bare_star_pattern_matches_the_root_only():
    rules = _rules("*.csv")
    assert is_excluded("keys.csv", rules)
    assert not is_excluded("config/local/keys.csv", rules)


def test_double_star_crosses_directories_including_zero():
    rules = _rules("config/local/**/*.csv")
    assert is_excluded("config/local/keys.csv", rules)
    assert is_excluded("config/local/modules/x/keys.csv", rules)
    assert not is_excluded("config/keys.csv", rules)


def test_a_parent_directory_match_excludes_its_contents():
    rules = _rules("credentials/")
    assert is_excluded("credentials/token-om.json", rules)
    assert is_excluded("credentials/encrypted/x.json", rules)


def test_negation_reincludes_and_the_last_match_wins():
    rules = _rules("tests/", "!tests/capabilities.py")
    assert is_excluded("tests/unit/test_x.py", rules)
    assert not is_excluded("tests/capabilities.py", rules)
    rules = _rules("!a.txt", "a.txt")
    assert is_excluded("a.txt", rules)


def test_star_never_crosses_a_slash():
    rules = _rules("config/*.json")
    assert is_excluded("config/llm.json", rules)
    assert not is_excluded("config/local/llm.json", rules)


# ── 2. The repo's own .dockerignore ──────────────────────────────────────────

def _repo_rules():
    return parse_dockerignore((ROOT / ".dockerignore").read_text(encoding="utf-8"))


def test_known_secret_shapes_under_config_local_are_excluded():
    rules = _repo_rules()
    for rel in (
        "config/local/sipp-deployer_accessKeys.csv",
        "config/local/plaid-config.json",
        "config/local/Pulumi.<stack>.yaml.backup",
        "config/local/modules/bank-downloader/bank-config.json.bak-2026-10-19",
        "config/local/modules/cash-management/plaid_tokens.json",
        "config/local/statement-migration/cache.json",
        "credentials/sipp-runner-key.json",
        ".env.local",
    ):
        assert is_excluded(rel, rules), f"{rel} would ship in the image"


def test_tenant_config_the_cloud_reads_still_ships():
    """The fix must not be 'exclude config/local/': the cloud's config bucket
    holds only llm/office-config/storage/tenant.json, so entities, sites and
    vendors reach a Cloud Run container ONLY through the baked directory."""
    rules = _repo_rules()
    for rel in ("config/local/entities.json", "config/local/sites.json",
                "config/local/vendors.json",
                "config/local/modules/om-manager/om-config.json",
                "config/prompts/om_case_agent.md"):
        assert not is_excluded(rel, rules), f"{rel} is needed in the image"


# ── 3. Secret detection, and the real context ────────────────────────────────

def test_the_scanner_sees_each_shape_that_shipped():
    assert "aws-access-key-id" in scan_text(
        "k.csv", f"Access key ID,Secret access key\n{_FAKE_KEY_ID},abc\n")
    assert "private-key" in scan_text("k.json", _PEM)
    assert "pulumi-secure-value" in scan_text(
        "Pulumi.x.yaml.backup", "config:\n  sipp:dbPassword:\n    secure: " + "v1:" + "q" * 30)
    hit = scan_text("plaid-config.json",
                    '{"client_id": "abc", "secret": "' + "s" * 30 + '"}')
    assert hit and hit[0].startswith("json-secret-field")


def test_the_scanner_ignores_placeholders_and_notes():
    assert not scan_text("c.json", '{"secret": "CHANGE_ME", "password": ""}')
    assert not scan_text("c.json", '{"_password_note": "kept in the vault"}')
    assert not scan_text("c.json", '{"token_path": "credentials/token-ap.json"}')
    assert not scan_text("doc.md", "AKIAIOSFODNN7EXAMPLE")


def test_findings_name_the_file_and_rule_never_the_value(tmp_path):
    (tmp_path / "plaid-config.json").write_text('{"secret": "' + "s" * 30 + '"}')
    out = secret_findings(tmp_path, ["plaid-config.json"])
    assert out and "s" * 30 not in out[0]


def test_the_real_build_context_ships_no_secret():
    files = context_files(ROOT)
    assert any(f.startswith("core/") for f in files), "context walk found no code"
    leaks = secret_findings(ROOT, files)
    assert not leaks, (
        "these files would ship in every image — exclude them in .dockerignore "
        f"with a **/ pattern: {leaks}")


def test_deploy_build_refuses_before_docker_build():
    """The check sits in deploy.py's build path, ahead of the first
    ``docker build`` — a test of the module alone would pass with nothing
    calling it."""
    source = (ROOT / "deploy.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    check_line = build_line = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "secret_findings" and check_line is None:
                check_line = node.lineno
        if isinstance(node, ast.List) and len(node.elts) >= 2:
            first = node.elts[:2]
            if all(isinstance(e, ast.Constant) for e in first) and \
                    [e.value for e in first] == ["docker", "build"]:
                build_line = node.lineno if build_line is None else min(build_line, node.lineno)
    assert check_line and build_line and check_line < build_line
