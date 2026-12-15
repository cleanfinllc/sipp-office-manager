"""A whitespace-only secret is "not configured", on every branch that reads one.

deploy.py seeds every unpopulated secret with a whitespace-only version,
because Cloud Run refuses a secret-ref that resolves to no version and Secret
Manager rejects a truly empty payload. Two readers have to honour that:

* `cloud-entrypoint.sh` must not WRITE the placeholder. `[ -n ]` is true for
  "\\n", and since config/local/ is baked into the image, writing it there
  destroyed the real credential at container start — Plaid went from PASS at
  4-7ms (2026-08-17T13:58) to FAIL at 0ms (2026-08-18T13:33), the first run
  after 3c0799e added that write.
* `run-infra-check.py::_load_creds` must not PARSE it. The env-var branch
  stripped and the disk branch did not, so the placeholder the entrypoint had
  written reached json.loads by the back door and reported the failure as
  corrupt credentials (`Expecting value: line 3 column 1 (char 2)`) rather
  than as an unconfigured integration.

The structural half of this contract lives in
test_entrypoint_provisions_canonical_paths.py; this file executes both.
"""

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "scripts" / "cloud-entrypoint.sh"


def _load_infra_check():
    spec = importlib.util.spec_from_file_location(
        "run_infra_check", ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── the shell guard, actually executed ────────────────────────────────────────

def _has_secret(value: str) -> bool:
    """Run cloud-entrypoint.sh's own has_secret() against a value."""
    # `eval`, not a bare `$(...)`: a bare command substitution EXECUTES the
    # extracted text instead of defining the function, leaving has_secret
    # undefined so every call returns non-zero — under which the
    # whitespace-is-unset assertions below pass for entirely the wrong reason.
    script = (
        f"eval \"$(sed -n '/^has_secret()/,/^}}/p' {ENTRYPOINT!s})\"\n"
        'if has_secret "$1"; then echo SET; else echo UNSET; fi\n'
    )
    out = subprocess.run(["bash", "-c", script, "_", value],
                         capture_output=True, text=True, check=True)
    # An undefined has_secret does not fail the script — the `if` simply takes
    # the else branch and answers UNSET, which looks like a correct rejection.
    # Fail loudly instead.
    assert not out.stderr.strip(), f"harness broken: {out.stderr.strip()}"
    assert out.stdout.strip() in {"SET", "UNSET"}, out.stdout
    return out.stdout.strip() == "SET"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize("placeholder", ["", " ", "\n", "\n\n", "  \n\t ", "\t"])
def test_shell_guard_treats_whitespace_as_unset(placeholder):
    """Every shape deploy.py's placeholder seeding can produce, plus the shape
    `echo` turns it into (one trailing newline becomes two on write)."""
    assert not _has_secret(placeholder)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.parametrize("real", [
    '{"client_id":"abc","secret":"xyz"}',
    '\n{"client_id":"abc"}\n',      # real JSON with surrounding newlines
    '{"a":1}\n',
])
def test_shell_guard_accepts_real_content(real):
    """The other half — a guard that rejected real payloads would silently
    stop provisioning every credential."""
    assert _has_secret(real)


# ── _load_creds, both branches ────────────────────────────────────────────────

def test_load_creds_ignores_a_whitespace_env_var(tmp_path, monkeypatch):
    mod = _load_infra_check()
    monkeypatch.setenv("SECRET_TEST_CRED", "\n")
    good = tmp_path / "real.json"
    good.write_text(json.dumps({"client_id": "abc", "secret": "xyz"}))

    assert mod._load_creds("SECRET_TEST_CRED", good)["client_id"] == "abc"


def test_load_creds_ignores_a_whitespace_file(tmp_path, monkeypatch):
    """The branch that shipped without the strip. The entrypoint writes the
    placeholder to disk, so this is the path that actually failed."""
    mod = _load_infra_check()
    monkeypatch.delenv("SECRET_TEST_CRED", raising=False)
    placeholder = tmp_path / "placeholder.json"
    placeholder.write_text("\n\n")          # exactly what `echo "\n" >` produces
    good = tmp_path / "real.json"
    good.write_text(json.dumps({"client_id": "abc", "secret": "xyz"}))

    # The placeholder must be skipped in favour of the next candidate path,
    # not raise a JSONDecodeError that reads as corrupt credentials.
    assert mod._load_creds("SECRET_TEST_CRED", placeholder, good)["client_id"] == "abc"


def test_all_whitespace_candidates_report_not_configured(tmp_path, monkeypatch):
    """When nothing real exists, the error must say "no credentials", which is
    actionable, rather than a parse error, which sends you to the wrong bug."""
    mod = _load_infra_check()
    monkeypatch.delenv("SECRET_TEST_CRED", raising=False)
    p1 = tmp_path / "a.json"
    p1.write_text("\n\n")
    p2 = tmp_path / "b.json"
    p2.write_text("   ")

    with pytest.raises(FileNotFoundError):
        mod._load_creds("SECRET_TEST_CRED", p1, p2)


def test_real_malformed_json_still_raises(tmp_path, monkeypatch):
    """The guard against over-fixing: genuinely corrupt content must still
    surface as a parse error, not be silently skipped."""
    mod = _load_infra_check()
    monkeypatch.delenv("SECRET_TEST_CRED", raising=False)
    broken = tmp_path / "broken.json"
    broken.write_text('{"client_id": "abc"')

    with pytest.raises(json.JSONDecodeError):
        mod._load_creds("SECRET_TEST_CRED", broken)
