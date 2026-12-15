"""`.env.local` has one reader, and it agrees with docker-compose about `$`.

compose loads `.env.local` as an env_file and interpolates `$VAR` inside values,
so a literal `$` is written `$$`. Every Python reader took the value verbatim,
and `deploy.py --action secrets` uploaded the `$$` form of TESLA_CLIENT_SECRET
to Secret Manager (v11–v13, 2026-10-01): production presented a wrong client
secret for three weeks and every Tesla token exchange answered
`unauthorized_client`.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from core import env_local

ROOT = Path(__file__).resolve().parents[2]


def test_dollar_dollar_is_a_literal_dollar(tmp_path):
    p = tmp_path / ".env.local"
    p.write_text("TESLA_CLIENT_SECRET=ta-secret.abc$$d\nPLAIN=x\n")
    got = env_local.read_env_local(p)
    assert got["TESLA_CLIENT_SECRET"] == "ta-secret.abc$d"
    assert got["PLAIN"] == "x"


def test_parse_follows_compose_env_file_rules():
    text = (
        "# comment\n"
        "\n"
        "export A=1\r\n"
        'B="quoted $$x"\n'
        "C='single'\n"
        "D = spaced \n"
        "NOEQUALS\n"
    )
    assert env_local.parse_env_local(text) == {"A": "1", "B": "quoted $x", "C": "single", "D": "spaced"}


def test_format_line_round_trips_a_value_with_a_dollar(tmp_path):
    line = env_local.format_env_local_line("K", "ta-secret.abc$d")
    assert line == "K=ta-secret.abc$$d", "compose needs the escaped form in the file"
    p = tmp_path / ".env.local"
    p.write_text(line + "\n")
    assert env_local.read_env_local(p)["K"] == "ta-secret.abc$d"


def test_missing_file_reads_empty(tmp_path):
    assert env_local.read_env_local(tmp_path / "nope") == {}


def test_apply_does_not_override_an_explicit_export(tmp_path, monkeypatch):
    p = tmp_path / ".env.local"
    p.write_text("ENV_LOCAL_TEST_KEY=from-file\n")
    monkeypatch.setenv("ENV_LOCAL_TEST_KEY", "exported")
    env_local.apply_env_local(p)
    import os
    assert os.environ["ENV_LOCAL_TEST_KEY"] == "exported"


def test_deploy_reads_env_local_through_the_shared_reader(tmp_path, monkeypatch):
    """deploy.py's own reader must un-escape, or `--action secrets` uploads `$$`."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_deploy_for_test", ROOT / "deploy.py")
    deploy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deploy)
    (tmp_path / ".env.local").write_text("TESLA_CLIENT_SECRET=ta-secret.abc$$d\n")
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    assert deploy._read_env_local() == {"TESLA_CLIENT_SECRET": "ta-secret.abc$d"}


def _python_files_touching_env_local():
    out = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", ".w10venv", ".venv", "node_modules")) or "/.venv" in rel:
            continue
        if rel == "core/env_local.py":
            continue
        if ".env.local" in p.read_text(encoding="utf-8", errors="replace"):
            out.append(p)
    return out


def test_no_script_hand_rolls_an_env_local_parser():
    """Derived: every non-test Python file that names `.env.local` and reads it
    must go through core.env_local. A `partition("=")` loop over the file is
    the verbatim read that uploaded the `$$` form."""
    offenders = []
    for p in _python_files_touching_env_local():
        src = p.read_text(encoding="utf-8", errors="replace")
        reads = re.search(r'\.env\.local[^\n]*\n(?:.*\n){0,8}?.*partition\("="\)', src) or (
            'partition("=")' in src and "read_text()" in src and "env_local" not in src)
        if reads and "core.env_local" not in src:
            offenders.append(p.relative_to(ROOT).as_posix())
    assert not offenders, f"hand-rolled .env.local parsers: {offenders}"


def test_the_derivation_found_the_known_readers():
    names = {p.relative_to(ROOT).as_posix() for p in _python_files_touching_env_local()}
    assert {"deploy.py", "scripts/tesla_setup.py", "scripts/enphase_oauth_setup.py",
            "scripts/tesla_partner_register.py",
            "modules/infra-check/scripts/run-infra-check.py"} <= names, names


def test_writers_escape_the_dollar():
    """The two OAuth setup scripts write secrets into .env.local; each must
    format through core.env_local so a `$` lands as `$$`."""
    for rel in ("scripts/tesla_setup.py", "scripts/enphase_oauth_setup.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        fstring_writes = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.JoinedStr)
            and any(isinstance(v, ast.Constant) and re.match(r"(TESLA|ENPHASE)_[A-Z_]+=", str(v.value))
                    for v in n.values)
        ]
        assert not fstring_writes, f"{rel} still writes a secret line with an f-string"
        assert "format_env_local_line" in src, rel
