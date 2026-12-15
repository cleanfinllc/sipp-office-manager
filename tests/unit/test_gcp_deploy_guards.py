"""W5 guards: the GCP deploy path must fail loudly, never read green while broken.

Every guard here was proved to FAIL against the pre-W5 deploy.py (see the PR):
GCP verify returned None whatever it found, migrations ran as sipp_app,
value-only secrets were a printout of manual commands, and Pulumi seeded
"placeholder" SecretVersions that once overwrote the real DB passwords.
"""
from __future__ import annotations

import importlib.util
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def deploy():
    spec = importlib.util.spec_from_file_location("deploy_module", ROOT / "deploy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def db_migrate():
    spec = importlib.util.spec_from_file_location(
        "db_migrate_module", ROOT / "scripts" / "db_migrate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _proc(stdout: str = "", returncode: int = 0) -> types.SimpleNamespace:
    return types.SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)


# ── verify exits non-zero on failure ──────────────────────────────────────────

def test_gcp_verify_exits_nonzero_when_nothing_is_deployed(deploy, monkeypatch):
    """The pre-W5 GCP verify printed "NOT DEPLOYED" for every resource and
    returned None — exit 0, green in CI. It must sys.exit(1)."""
    monkeypatch.setattr(deploy, "_ensure_gcp_auth", lambda: None)
    monkeypatch.setattr(deploy, "pulumi_output", lambda *a, **k: "test-project")
    monkeypatch.setattr(deploy, "run", lambda *a, **k: _proc(stdout="", returncode=1))
    monkeypatch.setattr(deploy, "_verify_deployed_images", lambda *a, **k: False)
    monkeypatch.setattr(deploy, "_gcp_iap_health_probe", lambda *a, **k: False)
    monkeypatch.setattr(deploy, "_ensure_proxy", lambda: False)
    with pytest.raises(SystemExit) as exc:
        deploy.action_verify("teststack", "gcp")
    assert exc.value.code == 1


# ── boot-secret guard refuses placeholder/empty critical secrets ──────────────

def test_boot_secret_guard_blocks_placeholder(deploy, monkeypatch):
    monkeypatch.setattr(deploy, "_gcp_secret_value", lambda p, n: "placeholder")
    with pytest.raises(SystemExit) as exc:
        deploy._gcp_assert_boot_secrets("test-project")
    assert exc.value.code == 1


def test_boot_secret_guard_blocks_empty(deploy, monkeypatch):
    monkeypatch.setattr(deploy, "_gcp_secret_value", lambda p, n: "")
    with pytest.raises(SystemExit):
        deploy._gcp_assert_boot_secrets("test-project")


def test_boot_secret_guard_passes_real_values(deploy, monkeypatch):
    monkeypatch.setattr(deploy, "_gcp_secret_value", lambda p, n: f"real-{n}")
    deploy._gcp_assert_boot_secrets("test-project")  # must not raise


def test_boot_secret_guard_covers_the_dashboard_hard_requirements(deploy):
    # dashboard/app.py hard-fails on Cloud Run without these two; the DDL and
    # app DB passwords are what the cold-start migrate authenticates with.
    assert {"dashboard-secret-key", "dashboard-api-key",
            "db-password", "db-postgres-password"} <= set(deploy._GCP_BOOT_SECRETS)


# ── migrations run as the owner role, against the proxy ───────────────────────

def test_gcp_migrate_runs_as_postgres_through_the_proxy(deploy, monkeypatch):
    """The owner-role trap: nothing on the GCP path set DB_DDL_USER, so the
    Alembic DSN fell back to DB_USER=sipp_app — a non-owner whose DDL silently
    rolls back. action_migrate must export DB_DDL_USER=postgres with its own
    password, pinned to the proxy host/port (an inherited DB_PORT=15433 from
    .env.local would migrate the LOCAL stack while reporting cloud success)."""
    monkeypatch.setattr(deploy, "_ensure_proxy", lambda: True)
    monkeypatch.setattr(deploy, "pulumi_output", lambda *a, **k: "test-project")
    monkeypatch.setattr(
        deploy, "_gcp_secret_value",
        lambda p, n: {"db-postgres-password": "ddl-pwd", "db-password": "app-pwd"}[n])
    monkeypatch.delenv("DB_DDL_PASSWORD", raising=False)
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    seen = {}

    def fake_run(cmd, env=None, check=True, **kw):
        seen["cmd"], seen["env"] = cmd, env or {}
        return _proc(returncode=0)

    monkeypatch.setattr(deploy, "run", fake_run)
    deploy.action_migrate("teststack", "gcp", fatal=True)
    assert seen["env"]["DB_DDL_USER"] == "postgres"
    assert seen["env"]["DB_DDL_PASSWORD"] == "ddl-pwd"
    assert seen["env"]["DB_PASSWORD"] == "app-pwd"
    # The proxy's own port, never Postgres's 5432 default
    # (tests/unit/test_no_silent_db_port_default.py).
    from db.connection import cloud_sql_proxy_port
    assert (seen["env"]["DB_HOST"], seen["env"]["DB_PORT"]) == (
        "127.0.0.1", str(cloud_sql_proxy_port()))


def test_gcp_migrate_refuses_placeholder_ddl_password(deploy, monkeypatch):
    monkeypatch.setattr(deploy, "_ensure_proxy", lambda: True)
    monkeypatch.setattr(deploy, "pulumi_output", lambda *a, **k: "test-project")
    monkeypatch.setattr(deploy, "_gcp_secret_value", lambda p, n: "placeholder")
    monkeypatch.delenv("DB_DDL_PASSWORD", raising=False)
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    with pytest.raises(SystemExit):
        deploy.action_migrate("teststack", "gcp", fatal=True)


def test_pulumi_program_injects_ddl_role_into_dashboard_env():
    src = (ROOT / "infra" / "gcp" / "__main__.py").read_text()
    assert '"DB_DDL_USER", value="postgres"' in src.replace("name=", "")
    assert '_sec_env("DB_DDL_PASSWORD", "db-postgres-password")' in src


# ── preflight: "could not verify" is not "drift" ──────────────────────────────

def test_preflight_reports_unverifiable_not_drift(db_migrate, monkeypatch, capsys):
    """verify_migration_state exits 2 when it CANNOT CHECK (no DB_PASSWORD,
    connection refused). The pre-W5 preflight folded that into the drift
    message, sending the operator at a schema problem that did not exist."""
    import subprocess as _sp
    monkeypatch.setattr(db_migrate, "_is_empty", lambda db: False)
    monkeypatch.setattr(_sp, "run", lambda *a, **k: _proc(returncode=2))
    assert db_migrate._preflight_upgrade(["om_db"]) is False
    err = capsys.readouterr().err
    assert "could not be VERIFIED" in err
    assert "drift found before upgrade" not in err


# ── value secrets + placeholder seeding ───────────────────────────────────────

def test_gcp_value_secrets_match_azure():
    src = (ROOT / "deploy.py").read_text()
    assert "_GCP_VALUE_SECRETS = _AZURE_VALUE_SECRETS" in src


def test_gcp_secrets_action_uploads_not_prints(deploy):
    """The GCP leg must UPLOAD the value-only secrets like AWS/Azure do. The
    old code printed gcloud commands for a human to run — and nobody did."""
    import inspect
    src = inspect.getsource(deploy.action_secrets)
    assert "_GCP_VALUE_SECRETS" in src
    assert "Manual secrets" not in src


def test_secret_version_backstop_is_checked_and_nonempty(deploy):
    """Secret Manager rejects an EMPTY payload, and the first backstop ignored
    the error — printing "seeded" 13 times while seeding nothing, after which
    the full up failed on every job's secret ref (measured 2026-08-14). The
    backstop must send a non-empty payload AND fail loudly on a bad exit."""
    import inspect
    src = inspect.getsource(deploy.action_secrets)
    backstop = src[src.index("ENSURE EVERY SECRET HAS A VERSION"):]
    assert 'input=b"\\n"' in backstop
    assert 'input=b""' not in backstop
    assert "returncode != 0" in backstop and "sys.exit" in backstop


def test_pulumi_program_never_seeds_placeholder_versions():
    """A Pulumi-published "placeholder" version became `latest` on 2026-06-12
    and destroyed the real db-postgres-password / db-readonly-password values.
    The program may create secret CONTAINERS only."""
    src = (ROOT / "infra" / "gcp" / "__main__.py").read_text()
    assert "SecretVersion" not in src
    assert "secret_data" not in src
    assert "seedSecretPlaceholders" not in src


# ── config-driven destroy-proofing ────────────────────────────────────────────

def test_deletion_protection_is_config_driven_defaulting_true():
    src = (ROOT / "infra" / "gcp" / "__main__.py").read_text()
    assert "deletion_protection=True" not in src, "hardcoded again"
    assert 'cfg.get_bool("dbDeletionProtection")' in src
    assert "deletion_protection=db_deletion_protection" in src


# ── IAP audience resolution ───────────────────────────────────────────────────

def test_iap_audience_resolution_order(deploy, monkeypatch):
    """Google-managed IAP OAuth exposes no client id and the OAuth Admin APIs
    are shut down, so the audience is config: IAP_CLIENT_ID env wins, then
    sipp:iapProgrammaticClientId stack config, then the legacy backend field.
    (Live-proven 2026-08-14: the sipp-runner SA uniqueId, allowlisted as an
    IAP programmatic client, passes as the impersonated token's audience.)"""
    monkeypatch.setenv("IAP_CLIENT_ID", "env-aud")
    assert deploy._gcp_iap_audience("acme", "p") == "env-aud"
    monkeypatch.delenv("IAP_CLIENT_ID")
    monkeypatch.setattr(deploy, "run", lambda *a, **k: _proc(stdout="cfg-aud\n"))
    assert deploy._gcp_iap_audience("acme", "p") == "cfg-aud"


# ── the static IP is substrate, not compute ───────────────────────────────────

def test_static_ip_is_declared_outside_the_skip_cloud_run_branch():
    """The DNS anchor must survive a compute-only (skipCloudRun=true) up.
    Declared inside the branch, phase 1 of --action all tries to DELETE the
    imported address — only the protect flag stopped it (measured live on the
    2026-08-14 rebuild). It must be top-level AND protected."""
    src = (ROOT / "infra" / "gcp" / "__main__.py").read_text()
    ip_pos = src.index('GlobalAddress("sipp-dashboard-ip"')
    branch_pos = src.index("if not skip_cloud_run:")
    assert ip_pos < branch_pos, "static IP declared inside the compute branch"
    ip_block = src[ip_pos:src.index(")", src.index("opts=", ip_pos))]
    assert "protect=True" in ip_block


# ── restore works on a non-superuser admin (Cloud SQL) ────────────────────────

def test_db_restore_grants_membership_for_no_drop_restores_too():
    """On Cloud SQL `postgres` is NOT a superuser: after a dump's ALTER OWNER
    TO sipp_app, COPY as postgres is denied and the table restores EMPTY while
    the run prints OK (measured: 22 empty tables, 2026-08-14). The membership
    grant must run for --no-drop restores, not only inside _drop_create_db."""
    src = (ROOT / "scripts" / "db-restore.py").read_text()
    assert "_ensure_admin_membership" in src
    main_body = src[src.index("def main()"):]
    call_pos = main_body.index("_ensure_admin_membership(")
    loop_pos = main_body.index("for db_name in to_restore:")
    assert call_pos < loop_pos, "membership grant must precede the restore loop"


def test_local_backup_prune_only_matches_timestamped_sets():
    """`ls -1dt */` also matched cloud/ and cloud-final-preteardown-* — the
    archives would have been rm -rf'd as soon as 14 newer sets existed.

    The rotation now lives in scripts/backup-sets.sh (ordered by name, not
    mtime); tests/unit/test_backup_rotation.py drives it against real archive
    directories. Here: both scripts prune only through it, and its glob is the
    timestamp pattern, never a bare */."""
    for name in ("local-backup.sh", "cloud-backup.sh"):
        src = (ROOT / "scripts" / name).read_text()
        assert "prune_backup_sets" in src, name
        assert "*/" not in src.split("prune_backup_sets", 1)[1], name
    helper = (ROOT / "scripts" / "backup-sets.sh").read_text()
    assert "20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]_*/" in helper
    assert " */" not in helper


# ── action_all's bootstrap phase must never delete an existing stack ──────────
#
# Measured 2026-08-15: running `--action all` against the already-live `acme`
# stack deleted 31 resources — the entire load balancer chain, all IAP
# bindings, and every one of the 22 Cloud Scheduler triggers — before
# deletion_protection stopped it from taking the Cloud Run Service/Jobs too.
# Phase 1's skipCloudRun=true makes Pulumi's diff read "desired state has
# zero compute resources", which DELETES them if the stack already has them.
# This is the same failure family `test_static_ip_is_declared_outside_the_
# skip_cloud_run_branch` pins for the static IP specifically (also measured
# live, one day earlier, on the 2026-08-14 rebuild) — that one was patched
# with a one-off protect=True; these tests pin the systemic fix instead.

def test_stack_has_resources_true_for_a_populated_stack(deploy, monkeypatch):
    monkeypatch.setattr(
        deploy, "run",
        lambda *a, **k: _proc(stdout='{"deployment": {"resources": ['
                                      + ",".join(['{"urn": "r%d"}' % i for i in range(10)])
                                      + "]}}"))
    assert deploy._stack_has_resources("acme", "gcp") is True


def test_stack_has_resources_false_for_a_fresh_stack(deploy, monkeypatch):
    monkeypatch.setattr(
        deploy, "run",
        lambda *a, **k: _proc(stdout='{"deployment": {"resources": [{"urn": "root"}]}}'))
    assert deploy._stack_has_resources("newstack", "gcp") is False


def test_stack_has_resources_defaults_safe_when_export_fails(deploy, monkeypatch):
    """Can't tell whether the stack is fresh or existing — assume existing
    (the non-deleting path) rather than risk another bootstrap-phase wipe."""
    monkeypatch.setattr(deploy, "run", lambda *a, **k: _proc(returncode=1))
    assert deploy._stack_has_resources("acme", "gcp") is True


def test_action_all_skips_bootstrap_phase_for_an_existing_stack(deploy, monkeypatch):
    monkeypatch.setattr(deploy, "_stack_has_resources", lambda *a, **k: True)
    calls = []
    monkeypatch.setattr(deploy, "action_up", lambda *a, **k: calls.append(("up", a, k)))
    monkeypatch.setattr(deploy, "action_build", lambda *a, **k: calls.append(("build",)))
    monkeypatch.setattr(deploy, "action_secrets", lambda *a, **k: calls.append(("secrets",)))
    monkeypatch.setattr(deploy, "action_grants", lambda *a, **k: calls.append(("grants",)))
    monkeypatch.setattr(deploy, "action_migrate", lambda *a, **k: calls.append(("migrate",)))
    monkeypatch.setattr(deploy, "action_verify", lambda *a, **k: calls.append(("verify",)))
    deploy.action_all("acme", "gcp")
    up_calls = [c for c in calls if c[0] == "up"]
    assert len(up_calls) == 1, "bootstrap (skip_cloud_run=True) up must not run against an existing stack"
    assert up_calls[0][2].get("skip_cloud_run") is False


def test_action_all_runs_bootstrap_phase_for_a_fresh_stack(deploy, monkeypatch):
    monkeypatch.setattr(deploy, "_stack_has_resources", lambda *a, **k: False)
    calls = []
    monkeypatch.setattr(deploy, "action_up", lambda *a, **k: calls.append(("up", a, k)))
    monkeypatch.setattr(deploy, "action_build", lambda *a, **k: calls.append(("build",)))
    monkeypatch.setattr(deploy, "action_secrets", lambda *a, **k: calls.append(("secrets",)))
    monkeypatch.setattr(deploy, "action_grants", lambda *a, **k: calls.append(("grants",)))
    monkeypatch.setattr(deploy, "action_migrate", lambda *a, **k: calls.append(("migrate",)))
    monkeypatch.setattr(deploy, "action_verify", lambda *a, **k: calls.append(("verify",)))
    deploy.action_all("newstack", "gcp")
    up_calls = [c for c in calls if c[0] == "up"]
    assert len(up_calls) == 2, "a fresh stack needs both the bootstrap and full up phases"
    assert up_calls[0][2].get("skip_cloud_run") is True
    assert up_calls[1][2].get("skip_cloud_run") is False


def test_bootstrap_preview_refuses_to_apply_planned_deletes(deploy, monkeypatch):
    plan = '{"steps": [{"op": "delete", "urn": "urn::gcp:cloudscheduler:Job::sched-x"}]}'
    monkeypatch.setattr(deploy, "run", lambda *a, **k: _proc(stdout=plan))
    with pytest.raises(SystemExit) as exc:
        deploy._refuse_if_bootstrap_preview_deletes("acme", "gcp")
    assert exc.value.code == 1


def test_bootstrap_preview_allows_apply_with_only_creates(deploy, monkeypatch):
    plan = '{"steps": [{"op": "create", "urn": "urn::gcp:cloudscheduler:Job::sched-x"}]}'
    monkeypatch.setattr(deploy, "run", lambda *a, **k: _proc(stdout=plan))
    deploy._refuse_if_bootstrap_preview_deletes("acme", "gcp")  # must not raise


def test_bootstrap_preview_guard_is_wired_into_the_skip_cloud_run_path(deploy):
    """The guard must run before the destructive `up`, and only on the
    skip_cloud_run=True path — the normal path legitimately deletes/replaces
    resources as part of ordinary infra changes."""
    import inspect
    src = inspect.getsource(deploy.action_up)
    guard_pos = src.index("_refuse_if_bootstrap_preview_deletes")
    up_pos = src.index('pulumi(["up"')
    assert guard_pos < up_pos
    # It must be gated on skip_cloud_run, not called unconditionally.
    guard_line = [l for l in src.splitlines() if "_refuse_if_bootstrap_preview_deletes" in l][0]
    prev_lines = src[:src.index(guard_line)].splitlines()
    assert prev_lines[-1].strip() == "if skip_cloud_run:"


# ── halt persists the paused state into stack config ──────────────────────────

def test_gcp_halt_and_resume_persist_jobs_paused(deploy):
    import inspect
    halt = inspect.getsource(deploy.action_halt)
    resume = inspect.getsource(deploy.action_resume)
    # The GCP legs (after the azure/aws early returns) must set the config —
    # otherwise the next `pulumi up` recreates every scheduler job UNPAUSED.
    gcp_halt = halt.split('unsupported("halt"')[1]
    gcp_resume = resume.split('unsupported("resume"')[1]
    assert '"sipp:jobsPaused", "true"' in gcp_halt
    assert '"sipp:jobsPaused", "false"' in gcp_resume
