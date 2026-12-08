"""Every file-backed secret must be provisioned where its reader looks.

Four separate instances of one defect landed on 2026-08-17 alone — gmail-sa-key,
plaid-config, the enphase value secrets, and qbo-creds — all the same shape:
the secret existed in Secret Manager, the infra program injected it into the
job environment, and ``cloud-entrypoint.sh`` either wrote it nowhere or wrote
it to a path nothing reads. Every one of them failed *quietly*: om_weekly's QBO
cost fetch was missing from the report for two months behind an ``rc=0``, and
only the supervisor LLM noticed.

Reviewing each new credential by eye is what produced four instances in one
day, so the invariant is mechanical:

    for every (ENV_VAR, secret) the infra program injects into the job
    environment, where deploy.py::_SECRET_FILE_MAP declares that secret's
    canonical file to be credentials/<path>, cloud-entrypoint.sh must write
    ${ENV_VAR} to ${CREDS_DIR}/<path>.

The three legs are owned by three different files that nobody edits together;
this test is the only place they meet.

Exceptions are listed explicitly below with a reason. A secret that is read
straight from the environment does not need a file — but that has to be an
assertion someone wrote down, not an omission.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "scripts" / "cloud-entrypoint.sh"
DEPLOY = ROOT / "deploy.py"
INFRA_GCP = ROOT / "infra" / "gcp" / "__main__.py"

# secret name -> why it needs no ${CREDS_DIR} write.
NO_FILE_NEEDED = {
    # core/providers/monitoring/local_overlay.py reads the env var itself
    # (CLOUD_SECRET_ENV = "SECRET_MONITORING_TOKENS") and rewrites the secret
    # in place on every rotation, so a container-local file would go stale.
    "monitoring-tokens": "read from the env by local_overlay.py, not a file",
    # The Plaid access tokens travel INSIDE plaid-config.json, which is
    # provisioned to config/local/. infra_check's probe reads the separate
    # module-path copy the entrypoint also writes.
    "plaid-tokens": "carried inside plaid-config.json; module-path copy for infra_check",
}


def _secret_file_map() -> dict[str, str]:
    """secret name -> canonical repo-relative path, from deploy.py."""
    src = DEPLOY.read_text(encoding="utf-8")
    body = src[src.index("_SECRET_FILE_MAP = {"):]
    body = body[:body.index("\n}")]
    out = {}
    for path, secret in re.findall(r'"([^"]+\.json)":\s*"([^"]+)"', body):
        out[secret] = path
    return out


def _job_secret_env() -> dict[str, str]:
    """secret name -> env var, from the GCP job secret list."""
    src = INFRA_GCP.read_text(encoding="utf-8")
    out = {}
    for env, secret in re.findall(r'\(\s*"([A-Z0-9_]+)",\s*"([a-z0-9-]+)"\s*\)', src):
        out.setdefault(secret, env)
    return out


def _entrypoint_writes() -> dict[str, str]:
    """env var -> destination path, from the entrypoint's redirections."""
    src = ENTRYPOINT.read_text(encoding="utf-8")
    out = {}
    for env, dest in re.findall(
            r'echo\s+"\$\{([A-Z0-9_]+)\}"\s*>\s*"([^"]+)"', src):
        out.setdefault(env, dest)
    return out


_FILE_SECRETS = sorted(
    s for s, p in _secret_file_map().items() if p.startswith("credentials/")
)


def test_the_three_sources_are_parseable():
    """A silent parse failure would make every check below vacuously pass —
    the same 'green while doing nothing' shape the guard exists to catch."""
    assert len(_secret_file_map()) >= 10
    assert len(_job_secret_env()) >= 10
    assert len(_entrypoint_writes()) >= 10
    assert "qbo-creds" in _FILE_SECRETS


@pytest.mark.parametrize("secret", _FILE_SECRETS)
def test_file_backed_secret_is_written_to_its_canonical_path(secret):
    if secret in NO_FILE_NEEDED:
        pytest.skip(f"{secret}: {NO_FILE_NEEDED[secret]}")

    canonical = _secret_file_map()[secret]          # e.g. credentials/qbo-creds.json
    env = _job_secret_env().get(secret)
    assert env, (
        f"secret '{secret}' has a canonical file ({canonical}) but the GCP job "
        f"secret list injects no env var for it — the container can never "
        f"materialise it")

    writes = _entrypoint_writes()
    assert env in writes, (
        f"cloud-entrypoint.sh never writes ${{{env}}} — secret '{secret}' is "
        f"mounted into the job and dropped on the floor. This is the "
        f"gmail-sa-key defect (2026-08-16).")

    expected = "${CREDS_DIR}/" + canonical[len("credentials/"):]
    assert writes[env] == expected, (
        f"${{{env}}} is written to {writes[env]}, but its canonical path is "
        f"{canonical} (i.e. {expected}). A credential provisioned somewhere "
        f"its reader does not look fails silently — this is the qbo-creds "
        f"defect (2026-08-17), which cost two months of om_weekly cost data "
        f"behind an rc=0.")


def test_no_env_var_is_injected_for_a_secret_nothing_provisions():
    """The mirror image: an env var wired into the job for a credential file
    the entrypoint no longer writes and deploy no longer uploads is dead
    config that reads as working wiring. ``SECRET_GDRIVE_TOKEN`` became
    exactly that when Drive moved to the service account (2026-08-17)."""
    file_map = _secret_file_map()
    writes = _entrypoint_writes()
    infra_src = INFRA_GCP.read_text(encoding="utf-8")
    dead = []
    for env, secret in re.findall(
            r'\(\s*"(SECRET_[A-Z0-9_]+)",\s*"([a-z0-9-]+)"\s*\)', infra_src):
        if secret in NO_FILE_NEEDED:
            continue
        if env not in writes and secret not in file_map:
            dead.append(f"{env} -> {secret}")
    assert not dead, (
        "job env injects secrets that nothing provisions or uploads:\n  "
        + "\n  ".join(dead))


def test_every_secret_guard_rejects_a_whitespace_placeholder():
    """A whitespace-only secret must not be written anywhere.

    deploy.py seeds every unpopulated secret with a whitespace-only version —
    Cloud Run refuses a secret-ref that resolves to no version, and Secret
    Manager rejects a truly empty payload. `[ -n "${SECRET_X:-}" ]` is TRUE
    for "\\n", so such a guard writes the placeholder as though it were a
    credential. Because config/local/ is baked into the IMAGE, that does not
    merely fail to supply a credential — it DESTROYS the real one at container
    start.

    Measured on Plaid: PASS at 4-7ms through 2026-08-17T13:58, then FAIL at
    0ms from 2026-08-18T13:33, the first scheduled run after 3c0799e added the
    config/local write. The commit that fixed Plaid's provisioning location is
    what broke Plaid, and it stayed broken for four days behind a YELLOW.

    Non-secret config (GCS_BUCKET, AGENT_MODULE) is deliberately exempt: those
    are plain values, never a Secret Manager payload.
    """
    src = ENTRYPOINT.read_text(encoding="utf-8")

    assert re.search(r'^has_secret\(\)', src, re.M), (
        "cloud-entrypoint.sh must define has_secret() — the one place the "
        "whitespace-placeholder contract is enforced")

    plain_config = {"GCS_BUCKET", "AGENT_MODULE"}
    bare = [
        var for var in re.findall(r'if \[ -n "\$\{([A-Z0-9_]+):-\}" \]; then', src)
        if var not in plain_config
    ]
    assert not bare, (
        "these guards use [ -n ], which is true for a whitespace-only "
        "placeholder and will overwrite baked-in credentials:\n  "
        + "\n  ".join(bare))


def test_secret_sourced_env_vars_all_use_the_guard():
    """Every env var the infra program feeds from a secret must be guarded by
    has_secret, not just the SECRET_-prefixed ones — GOOGLE_CREDENTIALS_JSON,
    AE_CREDENTIALS and INCORP_CREDS carry secrets under names that do not
    start with SECRET_, and a name-prefix sweep silently skips them."""
    src = ENTRYPOINT.read_text(encoding="utf-8")
    infra_src = INFRA_GCP.read_text(encoding="utf-8")

    secret_backed = set(re.findall(
        r'\(\s*"([A-Z0-9_]+)",\s*"[a-z0-9-]+"\s*\)', infra_src))
    guarded = set(re.findall(r'if has_secret "\$\{([A-Z0-9_]+):-\}"', src))
    written = set(re.findall(r'if \[ -n "\$\{([A-Z0-9_]+):-\}" \]; then', src))

    unguarded = sorted((secret_backed & written) - guarded)
    assert not unguarded, (
        "secret-backed env vars still guarded by [ -n ]:\n  "
        + "\n  ".join(unguarded))
