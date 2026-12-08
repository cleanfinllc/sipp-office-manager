"""deploy.py must not clobber a cloud-rotated token with a stale local copy.

Run #1362: an infra-check Cloud Run job refreshed the QBO access token and
wrote it back to Secret Manager, then ``deploy.py --action secrets`` re-uploaded
the stale local ``credentials/qbo-creds.json`` over it. Every QBO consumer then
started from the dead token and failed with ``invalid_grant``.

``action_secrets`` now skips uploading a secret whose newest version is NEWER
than the local file (a cloud rotation the local copy has not synced back to),
and fails open when the secret cannot be inspected.
"""
from __future__ import annotations

import importlib.util
import inspect
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Probe map: points the file-map loop at an existing repo file so the test does
# not depend on (or touch) real credential files.
PROBE_MAP = {"README.md": "qbo-creds"}


@pytest.fixture(scope="module")
def deploy():
    spec = importlib.util.spec_from_file_location("deploy_map_under_test", ROOT / "deploy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _patch_runtime(deploy, monkeypatch, latest_secs):
    """Route action_secrets down the GCP file-map loop with a fake cloud.

    Both subprocess seams must be patched: the env-sourced secret loop calls
    ``_gcloud_run`` directly (values go over stdin, never on the command line),
    and the file-map loop uploads via ``run``. Real ``gcloud`` calls would try
    an auth refresh and hang in CI/headless runs.
    """
    uploads = []
    monkeypatch.setattr(deploy, "_ensure_gcp_auth", lambda: None)
    monkeypatch.setattr(
        deploy, "pulumi_output",
        lambda name, *a, **k: "test-proj" if name == "projectId" else "us-east-1",
    )
    monkeypatch.setattr(deploy, "_read_env_local", lambda: {})
    monkeypatch.setattr(
        deploy, "_gcp_latest_secret_version_epoch",
        lambda p, n: (True, latest_secs)
    )
    monkeypatch.setattr(
        deploy, "_gcloud_run",
        lambda args, **kwargs: types.SimpleNamespace(stdout=b"", stderr=b"", returncode=0),
    )

    def fake_run(cmd, cwd=None, check=True, **kwargs):
        if (
            str(cmd[0]) == "gcloud"
            and "secrets" in cmd
            and "versions" in cmd
            and "add" in cmd
            and len(cmd) > 4
        ):
            # gcloud secrets versions add <secret-name> --data-file=- ...
            uploads.append(cmd[4])
        return types.SimpleNamespace(stdout=b"", stderr=b"", returncode=0)

    monkeypatch.setattr(deploy, "run", fake_run)
    return uploads


def test_skips_upload_when_secret_is_newer_than_local(deploy, monkeypatch, capsys):
    monkeypatch.setattr(deploy, "_SECRET_FILE_MAP", dict(PROBE_MAP))
    uploads = _patch_runtime(deploy, monkeypatch, latest_secs=10**18)  # far future
    deploy.action_secrets("acme", "gcp")
    assert "qbo-creds" not in uploads
    assert "SKIP qbo-creds" in capsys.readouterr().out


def test_uploads_when_local_file_is_newer(deploy, monkeypatch):
    local_mtime = (ROOT / "README.md").stat().st_mtime
    monkeypatch.setattr(deploy, "_SECRET_FILE_MAP", dict(PROBE_MAP))
    uploads = _patch_runtime(deploy, monkeypatch, latest_secs=local_mtime - 1000)
    deploy.action_secrets("acme", "gcp")
    assert "qbo-creds" in uploads


def test_fails_open_when_secret_unreadable(deploy, monkeypatch):
    """If the version look-up errors, keep today's behaviour (upload) rather
    than silently dropping a credential the operator expects deployed."""
    monkeypatch.setattr(deploy, "_SECRET_FILE_MAP", dict(PROBE_MAP))
    uploads = _patch_runtime(deploy, monkeypatch, latest_secs=None)
    deploy.action_secrets("acme", "gcp")
    assert "qbo-creds" in uploads


def test_skip_guard_runs_before_the_gcp_upload(deploy):
    """The guard decision must precede the destructive versions-add inside the
    file-map loop — the same shape the other deploy guard tests pin with
    inspect. Scoped to the loop because the env-sourced loop earlier in the
    function legitimately runs its own versions add first."""
    src = inspect.getsource(deploy.action_secrets)
    loop = src[src.index("for local_rel, secret_name in secret_map.items():"):]
    guard_pos = loop.index("_gcp_latest_secret_version_epoch")
    add_pos = loop.index('"versions", "add"')
    assert guard_pos < add_pos

# ── The guard failed open for its entire life (found 2026-09-01) ─────────────
#
# PR #151 added the newer-than-local skip, but its gcloud call passed the secret
# as `--secret=<name>` when it is a POSITIONAL argument. gcloud exited non-zero
# with "unrecognized arguments" on every invocation, the helper returned None,
# and the call site read None as "no newer cloud version" — so the guard never
# fired once. A deploy then replaced the live QBO refresh token with a week-old
# local copy, and QuickBooks went to invalid_grant. Both halves are pinned here:
# the command shape, and the fail-closed behaviour.

def test_versions_list_passes_the_secret_positionally(deploy):
    """`gcloud secrets versions list` takes the secret POSITIONALLY.

    `--secret=` is an unrecognized argument and makes the call fail every time.
    """
    import ast as _ast
    fn = _ast.parse(inspect.getsource(deploy._gcp_latest_secret_version_epoch).lstrip())
    # Scan CODE only — the docstring explains the old `--secret=` bug and must
    # not itself trip the check (the same trap this suite exists to avoid).
    body = fn.body[0].body
    if isinstance(body[0], _ast.Expr) and isinstance(body[0].value, _ast.Constant):
        body = body[1:]
    code = "\n".join(_ast.unparse(n) for n in body)
    assert "'versions', 'list', secret_name" in code.replace('"', "'"), (
        "the secret must be positional; `--secret=<name>` makes gcloud exit "
        "non-zero on every call, which silently disabled this guard")
    assert "--secret=" not in code


def test_lookup_failure_is_not_treated_as_safe(deploy, monkeypatch):
    """A failed lookup must report verified=False, never a bare 'no newer'.

    'I could not check' is not 'it is safe to clobber'.
    """
    monkeypatch.setattr(
        deploy, "_gcloud_run",
        lambda args, **kw: types.SimpleNamespace(
            stdout=b"", stderr=b"ERROR: (gcloud...) unrecognized arguments", returncode=2))
    verified, epoch = deploy._gcp_latest_secret_version_epoch("proj", "qbo-creds")
    assert verified is False, "a failed lookup must not be reported as verified"
    assert epoch is None


def test_absent_secret_is_safe_to_upload(deploy, monkeypatch):
    """NOT_FOUND means there is nothing to clobber — a first deploy must still
    be able to create the secret."""
    monkeypatch.setattr(
        deploy, "_gcloud_run",
        lambda args, **kw: types.SimpleNamespace(
            stdout=b"", stderr=b"NOT_FOUND: Secret [x] not found", returncode=1))
    verified, epoch = deploy._gcp_latest_secret_version_epoch("proj", "x")
    assert verified is True and epoch is None


def test_existing_secret_with_no_versions_is_safe(deploy, monkeypatch):
    monkeypatch.setattr(
        deploy, "_gcloud_run",
        lambda args, **kw: types.SimpleNamespace(stdout=b"", stderr=b"", returncode=0))
    assert deploy._gcp_latest_secret_version_epoch("proj", "x") == (True, None)


def test_upload_is_skipped_when_the_lookup_cannot_be_verified(deploy):
    """The call site must `continue` on an unverifiable lookup, not fall
    through to the versions-add."""
    src = inspect.getsource(deploy.action_secrets)
    loop = src[src.index("for local_rel, secret_name in secret_map.items():"):]
    guard = loop.index("if not verified:")
    add = loop.index('"versions", "add"')
    assert guard < add, "the fail-closed check must precede the upload"
    assert "continue" in loop[guard:add]
