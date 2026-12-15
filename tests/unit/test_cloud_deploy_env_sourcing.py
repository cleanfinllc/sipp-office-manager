"""Guard: `scripts/cloud-deploy.sh` sources PULUMI_CONFIG_PASSPHRASE.

Why this exists
---------------
`Pulumi.<stack>.yaml` holds ENCRYPTED values (`sipp:dbPassword`), so every
`pulumi preview`/`up` must decrypt them. `PULUMI_CONFIG_PASSPHRASE` is a Pulumi
stack variable, not an application one, so nothing else in the repo exports it —
and when it is missing the failure is:

    error: failed to decrypt: incorrect passphrase, please set
    PULUMI_CONFIG_PASSPHRASE to the correct passphrase

That names the variable but not where to get it, and reads as a corrupt stack
rather than a missing export. Measured 2026-09-15: a full deploy died at
`preflight` on exactly that, with the correct passphrase already sitting in
`.env.local`. The wrapper now sources it (like DB_PASSWORD) in `run_phase`, so
every phase — including `--only=preflight` — gets it.

The contract pinned here is an ORDER, and order is the whole point:
  1. an already-exported PULUMI_CONFIG_PASSPHRASE wins (an explicit export must
     never be silently replaced),
  2. then PULUMI_CONFIG_PASSPHRASE_FILE (Pulumi's own alternative),
  3. then .env.local,
and a trailing CR is stripped, because `.env.local` is maintained on WSL and has
carried CRLF — the same `\\r` trap documented for `db-postgres-password`.

Structure of the test: the function is EXTRACTED from the script and executed in
isolation (bash, temp cwd with a `.env.local`). Asserting on the script's text
alone would pass for a function that is never called, or that has the
precedence backwards; running it is the only thing that proves behaviour.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = ROOT / "scripts" / "cloud-deploy.sh"

PASSPHRASE = "6f1c0a9d4e2b8375a0c6e1f9d3b8451607ac2e5f918d4b6a"


def _extract_function(name: str) -> str:
    """The text of `name() { ... }` from the script, by brace-column, not count.

    Stops at the first line that is exactly `}` — bash function bodies in this
    script end that way and are not nested at column 0.
    """
    res = subprocess.run(
        ["awk", f"/^{name}\\(\\) \\{{/{{f=1}} f{{print}} f&&/^\\}}$/{{exit}}", str(SCRIPT)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    body = res.stdout
    assert body.startswith(f"{name}() {{"), f"could not extract {name}() from {SCRIPT}"
    return body


def _run(body: str, tmp_path: Path, env: dict, env_local: str | None = None) -> dict:
    """Execute the extracted function in bash and report the resulting variable."""
    if env_local is not None:
        (tmp_path / ".env.local").write_text(env_local, encoding="utf-8")

    script = f"""
set -u
log() {{ echo "LOG:$*"; }}
{body}
ensure_pulumi_env
printf 'VAL=%s\\n' "${{PULUMI_CONFIG_PASSPHRASE-<unset>}}"
"""
    run_env = {k: v for k, v in os.environ.items()
               if not k.startswith("PULUMI_CONFIG_PASSPHRASE")}
    run_env.update(env)

    res = subprocess.run(["bash", "-c", script], cwd=tmp_path, env=run_env,
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, f"bash failed: {res.stderr}"
    out = {}
    for line in res.stdout.splitlines():
        if line.startswith("VAL="):
            out["value"] = line[len("VAL="):]
        if line.startswith("LOG:"):
            out["log"] = line[len("LOG:"):]
    return out


@pytest.fixture(scope="module")
def body() -> str:
    return _extract_function("ensure_pulumi_env")


def test_sourced_from_env_local_when_unset(body, tmp_path):
    """The 2026-09-15 failure: passphrase in .env.local, not in the environment."""
    got = _run(body, tmp_path, env={}, env_local=f"PULUMI_CONFIG_PASSPHRASE={PASSPHRASE}\n")
    assert got["value"] == PASSPHRASE
    assert ".env.local" in got.get("log", "")


def test_trailing_cr_is_stripped(body, tmp_path):
    """.env.local has carried CRLF; a trailing CR would silently corrupt the value."""
    got = _run(body, tmp_path, env={}, env_local=f"PULUMI_CONFIG_PASSPHRASE={PASSPHRASE}\r\n")
    assert got["value"] == PASSPHRASE


def test_existing_export_wins(body, tmp_path):
    """An explicit export must never be replaced by the file's value."""
    got = _run(body, tmp_path, env={"PULUMI_CONFIG_PASSPHRASE": "already-set"},
               env_local=f"PULUMI_CONFIG_PASSPHRASE={PASSPHRASE}\n")
    assert got["value"] == "already-set"


def test_passphrase_file_short_circuits(body, tmp_path):
    """PULUMI_CONFIG_PASSPHRASE_FILE is Pulumi's own alternative — leave it alone."""
    got = _run(body, tmp_path, env={"PULUMI_CONFIG_PASSPHRASE_FILE": "/tmp/pp.txt"},
               env_local=f"PULUMI_CONFIG_PASSPHRASE={PASSPHRASE}\n")
    assert got["value"] == "<unset>"


def test_missing_everywhere_warns_and_leaves_unset(body, tmp_path):
    """Absent everywhere: warn loudly, do not invent a value."""
    got = _run(body, tmp_path, env={}, env_local="DB_PASSWORD=x\n")
    assert got["value"] == "<unset>"
    assert "WARNING" in got.get("log", "")


def test_run_phase_actually_calls_it():
    """A sourced-but-never-called helper fixes nothing (the live 2026-09-15 trace)."""
    run_phase = _extract_function("run_phase")
    phase_body = run_phase.split('log "START $p"', 1)
    assert len(phase_body) == 2, "run_phase no longer logs 'START $p' — update this guard"
    assert "ensure_pulumi_env" in phase_body[1].split("\n\n", 1)[0], (
        "run_phase does not call ensure_pulumi_env(); pulumi preview/up will fail "
        "to decrypt the stack unless the operator exported the passphrase by hand"
    )