"""A service_account tenant must have its delegation key PROVISIONED.

Found 2026-08-16 by the autonomous production loop. `tenant.json` sets
`gmail_auth = "service_account"`, so `core/google_delegation.py` resolves a key
from ``GMAIL_SA_KEY_FILE`` -> ``GOOGLE_APPLICATION_CREDENTIALS`` -> the default
``credentials/sipp-runner-key.json``. In a Cloud Run job container **none of the
three existed**: all four mail checks failed with "no service-account key
found", which took eight agents down with them.

The deployment did provision five ``token-*`` OAuth secrets — the credential
shape for the mode this tenant is NOT using. Having them is not a substitute,
and their presence is exactly what made the gap look like it could not exist.

These tests assert the three legs that must agree: deploy.py uploads the key,
the Pulumi program declares the secret and mounts it into jobs, and the
entrypoint writes it where the resolver looks.
"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "scripts" / "cloud-entrypoint.sh"
GCP_PROGRAM = ROOT / "infra" / "gcp" / "__main__.py"

SECRET_NAME = "gmail-sa-key"
ENV_VAR = "SECRET_GMAIL_SA_KEY"


@pytest.fixture(scope="module")
def resolution_env_vars() -> list[str]:
    """The env vars google_delegation actually consults, read from the source.

    Derived rather than hardcoded: if the resolution order is ever changed, this
    test should follow it instead of silently pinning a stale name.
    """
    src = (ROOT / "core" / "google_delegation.py").read_text(encoding="utf-8")
    found = [v for v in ("GMAIL_SA_KEY_FILE", "GOOGLE_APPLICATION_CREDENTIALS")
             if v in src]
    assert found, "google_delegation.py names no SA-key env var — resolution changed"
    return found


def test_deploy_uploads_the_sa_key_as_a_secret():
    import deploy
    mapped = {v: k for k, v in deploy._SECRET_FILE_MAP.items()}
    assert SECRET_NAME in mapped, (
        f"deploy.py._SECRET_FILE_MAP has no {SECRET_NAME!r} entry, so "
        "`--action secrets` never uploads the delegation key and a "
        "service_account tenant has no mail credential in the cloud at all."
    )
    assert mapped[SECRET_NAME].endswith("sipp-runner-key.json"), (
        f"{SECRET_NAME} maps to {mapped[SECRET_NAME]!r}, not the SA key file"
    )


def test_pulumi_declares_the_secret_and_mounts_it_into_jobs():
    src = GCP_PROGRAM.read_text(encoding="utf-8")
    assert f'"{SECRET_NAME}"' in src, (
        f"{SECRET_NAME} is not in the GCP program's _SECRET_NAMES, so the "
        "secret container is never created and the job env cannot resolve it."
    )
    assert ENV_VAR in src, (
        f"{ENV_VAR} is not wired into the job environment, so the entrypoint "
        "has nothing to write even when the secret exists."
    )


def test_entrypoint_writes_the_key_where_the_resolver_looks(resolution_env_vars):
    src = ENTRYPOINT.read_text(encoding="utf-8")
    assert ENV_VAR in src, (
        f"cloud-entrypoint.sh never reads {ENV_VAR}, so the mounted secret is "
        "dropped on the floor."
    )
    assert "sipp-runner-key.json" in src, (
        "cloud-entrypoint.sh does not write the SA key to the default path"
    )
    assert any(v in src for v in resolution_env_vars), (
        "the entrypoint writes the key but exports none of "
        f"{resolution_env_vars} — the resolver's own search path"
    )


def test_oauth_tokens_are_not_treated_as_a_delegation_credential():
    """The five token-* secrets must not be mistaken for delegation coverage.

    They are the OAuth-mode shape. This asserts the SA key is wired
    *in addition to* them, not that either one alone is enough — the exact
    reasoning error that left production without a mail credential.
    """
    import deploy
    files = deploy._SECRET_FILE_MAP
    assert any("token-om" in v for v in files.values()), "OAuth tokens vanished"
    assert any("sipp-runner-key" in k for k in files), (
        "OAuth tokens are present but the delegation key is not — a "
        "service_account tenant cannot authenticate with token-*.json"
    )


def test_entrypoint_writes_qbo_creds_to_the_canonical_path():
    """fetch-qbo-costs.py reads ONLY credentials/qbo-creds.json (canonical
    since 2026-06-12, per its own docstring); the entrypoint kept writing the
    two pre-canonicalization module paths. om_weekly's QBO cost fetch was
    silently broken in every cloud run since — found 2026-08-17 by the GUI
    sweep's supervisor review (risk HIGH on a rc=0 run)."""
    src = ENTRYPOINT.read_text(encoding="utf-8")
    assert 'SECRET_QBO_CREDS}" > "${CREDS_DIR}/qbo-creds.json' in src, (
        "cloud-entrypoint.sh does not write qbo-creds.json to credentials/ — "
        "the canonical location fetch-qbo-costs.py reads"
    )
