#!/usr/bin/env python3
"""
gcp-setup.py — One-click GCP setup from absolute zero.

Recreates the complete SIPP Office Manager GCP environment including:
  - GCP API enablement
  - IAM roles for the deployer account and sipp-runner service account
  - All GCP infrastructure via Pulumi (Cloud SQL, GCS, Artifact Registry,
    Secret Manager, Cloud Run Service + Jobs, Cloud Scheduler)
  - Cloud SQL database schema (all 4 databases)
  - Secret Manager secrets uploaded from local credentials
  - Docker images built and pushed to Artifact Registry
  - End-to-end health verification

Run this after:
  a) First deployment of a new customer, OR
  b) Disaster recovery — GCP project wiped and being rebuilt from scratch

Prerequisites:
    gcloud CLI installed and authenticated:
        gcloud auth login
        gcloud auth application-default login
    pulumi CLI installed:
        https://www.pulumi.com/docs/get-started/install/
    Docker Desktop running
    pg_dump + psql installed (PostgreSQL client tools)
    All local credentials in place:
        credentials/credentials.json  (Google OAuth2 client)
        credentials/token-*.json      (Gmail OAuth tokens)
        credentials/qbo-creds.json
        credentials/ae-credentials.json
        etc.

Usage:
    # New customer first deployment
    python scripts/gcp-setup.py --stack acme --project acme-office-manager

    # Disaster recovery — rebuild from backup from backup
    python scripts/gcp-setup.py --stack your-tenant --project your-gcp-project-id \\
        --restore-backup backups/2026-06-02_143000

    # Skip steps already done (re-entrant)
    python scripts/gcp-setup.py --stack your-tenant --project your-gcp-project-id \\
        --skip-apis --skip-iam --skip-pulumi

    # Dry-run: print what would be done without making changes
    python scripts/gcp-setup.py --stack your-tenant --project your-gcp-project-id --dry-run
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT     = Path(__file__).resolve().parents[1]
INFRA    = ROOT / "infra" / "gcp"
SCHEMA   = ROOT / "db" / "schema_postgres.sql"
SCRIPTS  = ROOT / "scripts"

# ── GCP APIs required by SIPP Office Manager ─────────────────────────────────
REQUIRED_APIS = [
    "run.googleapis.com",
    "sqladmin.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudscheduler.googleapis.com",
    "storage.googleapis.com",
    "iap.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "compute.googleapis.com",
    "servicenetworking.googleapis.com",
    "vpcaccess.googleapis.com",
]

# ── IAM roles the deployer account needs ─────────────────────────────────────
DEPLOYER_ROLES = [
    "roles/editor",                        # broad project access
    "roles/iam.serviceAccountAdmin",       # create + manage SAs
    "roles/iam.serviceAccountUser",        # attach SAs to Cloud Run
    "roles/resourcemanager.projectIamAdmin",  # grant roles to SAs
    "roles/secretmanager.admin",           # create + manage secrets
    "roles/storage.admin",                 # create + manage GCS
    "roles/artifactregistry.admin",        # create + manage Artifact Registry
    "roles/run.admin",                     # deploy Cloud Run
    "roles/cloudsql.admin",                # manage Cloud SQL
    "roles/cloudscheduler.admin",          # manage Cloud Scheduler
    # Read + set the dashboard's IAP access policy (sipp:iapMembers). Editor
    # lacks iap.webServices.getIamPolicy; infra/gcp also self-grants this.
    "roles/iap.admin",
    # Mint IAP-audience ID tokens as sipp-runner: deploy.py --action verify and
    # tests/test_cloud_deploy.py probe /health through the LB by impersonation.
    "roles/iam.serviceAccountTokenCreator",
]

# ── IAM roles granted to the sipp-runner service account ─────────────────────
SA_ROLES = [
    "roles/run.invoker",
    "roles/secretmanager.secretAccessor",
    "roles/storage.objectAdmin",
    "roles/cloudsql.client",
    "roles/artifactregistry.reader",
]

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def section(title: str) -> None:
    print(f"\n{'='*62}\n  {title}\n{'='*62}")

def run(cmd: list[str], cwd: Path = ROOT, check: bool = True,
        capture: bool = False, env: dict = None) -> subprocess.CompletedProcess:
    """Run a subprocess. On failure print stderr and exit unless check=False."""
    disp = " ".join(str(c) for c in cmd)
    print(f"  $ {disp}")
    kwargs: dict = {"cwd": str(cwd)}
    if env:
        kwargs["env"] = env
    if capture:
        kwargs.update({"capture_output": True, "text": True})
    r = subprocess.run(cmd, **kwargs)
    if check and r.returncode != 0:
        if capture:
            print(r.stderr or r.stdout, file=sys.stderr)
        print(f"\n  ERROR: command exited {r.returncode}", file=sys.stderr)
        sys.exit(r.returncode)
    return r

def gcloud(*args, project: str, check: bool = True,
           capture: bool = False) -> subprocess.CompletedProcess:
    cmd = ["gcloud"] + list(args) + [f"--project={project}"]
    return run(cmd, check=check, capture=capture)

def _iam_member(email: str) -> str:
    """IAM member for a gcloud account: a service account is not a user."""
    kind = "serviceAccount" if email.endswith(".gserviceaccount.com") else "user"
    return f"{kind}:{email}"

def deployer_email(project: str) -> str:
    r = run(["gcloud", "config", "get-value", "account", f"--project={project}"],
            capture=True, check=False)
    return r.stdout.strip()

def _proxy_port() -> int:
    """The port scripts/cloud-sql-proxy.py listens on (not 5432; db.connection owns it)."""
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from db.connection import cloud_sql_proxy_port
    return cloud_sql_proxy_port()


def wait_for_proxy(host: str = "127.0.0.1", port: int | None = None, timeout: int = 60) -> bool:
    import socket
    port = port or _proxy_port()
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=2):
                return True
        except OSError:
            time.sleep(2)
    return False

# ─────────────────────────────────────────────────────────────────────────────
# Step functions
# ─────────────────────────────────────────────────────────────────────────────

def step_enable_apis(project: str, dry_run: bool) -> None:
    section("STEP 1 — Enable GCP APIs")
    print(f"  Enabling {len(REQUIRED_APIS)} APIs in project {project} ...")
    if dry_run:
        for api in REQUIRED_APIS:
            print(f"  [dry-run] would enable {api}")
        return
    # Enable in one batch call (much faster than one at a time)
    gcloud("services", "enable", *REQUIRED_APIS, project=project)
    print(f"  All {len(REQUIRED_APIS)} APIs enabled.")

def step_iam_deployer(project: str, dry_run: bool) -> None:
    section("STEP 2 — Grant IAM roles to deployer account")
    email = deployer_email(project)
    if not email:
        print("  WARN: could not determine deployer account — run `gcloud auth login` first")
        return
    print(f"  Deployer: {email}")
    for role in DEPLOYER_ROLES:
        print(f"  Granting {role} ...", end="", flush=True)
        if dry_run:
            print(" [dry-run]")
            continue
        r = gcloud(
            "projects", "add-iam-policy-binding", project,
            f"--member={_iam_member(email)}", f"--role={role}",
            "--condition=None",
            project=project, check=False, capture=True,
        )
        print(" OK" if r.returncode == 0 else f" WARN ({r.stderr.strip()[-80:]})")

def step_iam_service_account(project: str, dry_run: bool) -> None:
    section("STEP 3 — Create sipp-runner service account + grant roles")
    sa_id    = "sipp-runner"
    sa_email = f"{sa_id}@{project}.iam.gserviceaccount.com"

    if not dry_run:
        # Create SA (idempotent — fails silently if already exists)
        r = gcloud(
            "iam", "service-accounts", "create", sa_id,
            "--display-name=SIPP Office Manager Runner",
            project=project, check=False, capture=True,
        )
        if r.returncode == 0:
            print(f"  Created service account: {sa_email}")
        else:
            print(f"  Service account already exists: {sa_email}")

    for role in SA_ROLES:
        print(f"  Granting {role} to {sa_id} ...", end="", flush=True)
        if dry_run:
            print(" [dry-run]")
            continue
        r = gcloud(
            "projects", "add-iam-policy-binding", project,
            f"--member=serviceAccount:{sa_email}",
            f"--role={role}",
            "--condition=None",
            project=project, check=False, capture=True,
        )
        print(" OK" if r.returncode == 0 else f" WARN ({r.stderr.strip()[-80:]})")

def step_pulumi_up(stack: str, skip_cloud_run: bool, dry_run: bool) -> None:
    label = "without Cloud Run" if skip_cloud_run else "full (with Cloud Run)"
    section(f"STEP 4 — Pulumi up ({label})")
    if dry_run:
        print(f"  [dry-run] would run: pulumi up --stack {stack} (skip_cloud_run={skip_cloud_run})")
        return

    env = os.environ.copy()
    if skip_cloud_run:
        run(["pulumi", "config", "set", "sipp:skipCloudRun", "true", "--stack", stack],
            cwd=INFRA)

    run(["pulumi", "up", "--stack", stack, "--yes", "--logtostderr"],
        cwd=INFRA)

    if skip_cloud_run:
        run(["pulumi", "config", "set", "sipp:skipCloudRun", "false", "--stack", stack],
            cwd=INFRA)

def step_db_schema(project: str, dry_run: bool) -> None:
    section("STEP 5 — Initialize database schema")

    psql = shutil.which("psql")
    if not psql:
        print("  ERROR: psql not found — install PostgreSQL client tools", file=sys.stderr)
        print("    Windows: https://www.postgresql.org/download/windows/")
        print("    Mac:     brew install postgresql")
        sys.exit(1)

    # Resolve DB password
    password = os.environ.get("DB_PASSWORD", "")
    if not password:
        try:
            from google.cloud import secretmanager
            client = secretmanager.SecretManagerServiceClient()
            name   = f"projects/{project}/secrets/db-password/versions/latest"
            resp   = client.access_secret_version(request={"name": name})
            password = resp.payload.data.decode("utf-8").strip()
            print("  DB password loaded from Secret Manager")
        except Exception as e:
            print(f"  WARN: Could not load DB password from Secret Manager: {e}")
            import getpass
            password = getpass.getpass("  DB password: ")

    # Start Cloud SQL proxy
    print("  Starting Cloud SQL proxy ...")
    if dry_run:
        print("  [dry-run] would start proxy and apply schema to all 4 databases")
        return

    proxy_proc = subprocess.Popen(
        [sys.executable, str(SCRIPTS / "cloud-sql-proxy.py"), "start"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    print(f"  Waiting for proxy on localhost:{_proxy_port()} ...", end="", flush=True)
    if not wait_for_proxy(timeout=90):
        proxy_proc.terminate()
        print(" TIMEOUT")
        print("  ERROR: Cloud SQL proxy did not start. Check GCP credentials.", file=sys.stderr)
        sys.exit(1)
    print(" ready")

    env = os.environ.copy()
    env["PGPASSWORD"] = password
    # Cloud SQL tables are owned by postgres, not sipp_app. The DDL path here
    # must run as an explicit DDL user (DB_DDL_USER, default postgres) or a
    # non-owner ALTER fails and, per this repo's history, silently rolls back
    # the whole transaction. env["PGPASSWORD"] above uses the DDL password when
    # set, falling back to the app password for plain-proxy local installs.
    ddl_user = os.environ.get("DB_DDL_USER", "postgres")
    ddl_password = os.environ.get("DB_DDL_PASSWORD") or password
    env["PGPASSWORD"] = ddl_password

    # Section-scoped apply: each schema section is applied only to its owner DB
    # (resolved from the "(xxx_db)" tag in the section header) so every table
    # lives in exactly one database — no wholesale cross-DB duplication.
    import tempfile
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from db.apply_schema import split_schema_by_db
    per_db = split_schema_by_db()
    for db, sql in per_db.items():
        print(f"  Applying schema to {db} ...", end="", flush=True)
        with tempfile.NamedTemporaryFile("w", suffix=f"_{db}.sql", delete=False) as tf:
            tf.write(sql)
            tf_path = tf.name
        r = subprocess.run(
            [psql, "--host=127.0.0.1", f"--port={_proxy_port()}",
             f"--username={ddl_user}", f"--dbname={db}",
             "--no-password", "-v", "ON_ERROR_STOP=1", "-f", tf_path],
            env=env, capture_output=True, text=True,
        )
        os.unlink(tf_path)
        if r.returncode == 0:
            print(f" OK ({sql.count('CREATE TABLE')} tables)")
        else:
            print(f" FAIL\n  {r.stderr[-300:]}")

    proxy_proc.terminate()
    print("  Schema initialization complete.")

def step_enable_pgvector(project: str, dry_run: bool) -> None:
    section("STEP 5b — Enable pgvector extension (RAG)")
    print("  NOTE: pgvector must be enabled once per database manually:")
    print("    python scripts/cloud-sql-proxy.py start")
    print("    Then connect to each DB and run:")
    print("    CREATE EXTENSION IF NOT EXISTS vector;")
    print("  Automated enablement requires superuser — skipping in this script.")

def step_secrets(stack: str, project: str, dry_run: bool) -> None:
    section("STEP 6 — Upload secrets to Secret Manager")
    if dry_run:
        print("  [dry-run] would run: python deploy.py --stack {stack} --cloud gcp --action secrets")
        return
    run([sys.executable, str(ROOT / "deploy.py"),
         "--stack", stack, "--cloud", "gcp", "--action", "secrets"])

def step_build(stack: str, dry_run: bool) -> None:
    section("STEP 7 — Build and push Docker images")
    if dry_run:
        print(f"  [dry-run] would run: python deploy.py --stack {stack} --cloud gcp --action build")
        return
    run([sys.executable, str(ROOT / "deploy.py"),
         "--stack", stack, "--cloud", "gcp", "--action", "build"])

def step_pulumi_up_full(stack: str, dry_run: bool) -> None:
    section("STEP 8 — Pulumi up (enable Cloud Run now that images exist)")
    step_pulumi_up(stack, skip_cloud_run=False, dry_run=dry_run)

def step_restore_backup(backup_dir: Path, project: str, dry_run: bool) -> None:
    section("STEP 5c — Restore database from backup")
    if not backup_dir.exists():
        print(f"  ERROR: Backup directory not found: {backup_dir}", file=sys.stderr)
        sys.exit(1)
    if dry_run:
        print(f"  [dry-run] would restore from: {backup_dir}")
        return
    run([sys.executable, str(SCRIPTS / "db-restore.py"),
         "--backup", str(backup_dir), "--no-drop"])

def step_verify(stack: str, dry_run: bool) -> None:
    section("STEP 9 — Verify deployment")
    if dry_run:
        print(f"  [dry-run] would run: python deploy.py --stack {stack} --cloud gcp --action verify")
        return
    run([sys.executable, str(ROOT / "deploy.py"),
         "--stack", stack, "--cloud", "gcp", "--action", "verify"])

# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="One-click GCP setup from absolute zero for SIPP Office Manager",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Fresh deployment for new customer
  python scripts/gcp-setup.py --stack acme --project acme-office-manager

  # Disaster recovery from backup
  python scripts/gcp-setup.py --stack your-tenant --project your-gcp-project-id \\
      --restore-backup backups/2026-06-02_143000

  # Skip already-completed steps (re-entrant)
  python scripts/gcp-setup.py --stack your-tenant --project your-gcp-project-id \\
      --skip-apis --skip-iam --skip-pulumi

  # Dry-run — print all steps without making changes
  python scripts/gcp-setup.py --stack your-tenant --project your-gcp-project-id --dry-run
        """,
    )

    parser.add_argument("--stack",   required=True,
                        help="Pulumi stack name (e.g. your-tenant)")
    parser.add_argument("--project", required=True,
                        help="GCP project ID (e.g. your-gcp-project-id)")

    # Step skip flags (re-entrant — allow resuming from any point)
    parser.add_argument("--skip-apis",    action="store_true", help="Skip API enablement")
    parser.add_argument("--skip-iam",     action="store_true", help="Skip IAM role grants")
    parser.add_argument("--skip-pulumi",  action="store_true", help="Skip all Pulumi steps")
    parser.add_argument("--skip-schema",  action="store_true", help="Skip DB schema init")
    parser.add_argument("--skip-secrets", action="store_true", help="Skip secret uploads")
    parser.add_argument("--skip-build",   action="store_true", help="Skip Docker build + push")
    parser.add_argument("--skip-verify",  action="store_true", help="Skip verification")

    # Restore from backup (disaster recovery)
    parser.add_argument("--restore-backup", metavar="DIR", default=None,
                        help="Path to db-backup.py output dir to restore from")

    parser.add_argument("--dry-run", action="store_true",
                        help="Print all steps without making any changes")

    args = parser.parse_args()

    dry = args.dry_run
    if dry:
        print("\n  *** DRY RUN MODE — no changes will be made ***\n")

    print(f"\n{'='*62}")
    print("  SIPP Office Manager — GCP Setup")
    print(f"  Stack  : {args.stack}")
    print(f"  Project: {args.project}")
    print(f"{'='*62}")

    # ── Step 1: Enable APIs ───────────────────────────────────────────────────
    if not args.skip_apis:
        step_enable_apis(args.project, dry)
    else:
        print("\n  [SKIP] API enablement")

    # ── Step 2: Deployer IAM ──────────────────────────────────────────────────
    if not args.skip_iam:
        step_iam_deployer(args.project, dry)
    else:
        print("\n  [SKIP] Deployer IAM roles")

    # ── Step 3: Service account IAM ──────────────────────────────────────────
    if not args.skip_iam:
        step_iam_service_account(args.project, dry)
    else:
        print("\n  [SKIP] Service account IAM roles")

    # ── Step 4: Pulumi up phase 1 (infra without Cloud Run) ──────────────────
    if not args.skip_pulumi:
        step_pulumi_up(args.stack, skip_cloud_run=True, dry_run=dry)
    else:
        print("\n  [SKIP] Pulumi (phase 1)")

    # ── Step 5: DB schema or restore ─────────────────────────────────────────
    if not args.skip_schema:
        if args.restore_backup:
            step_restore_backup(Path(args.restore_backup), args.project, dry)
        else:
            step_db_schema(args.project, dry)
        step_enable_pgvector(args.project, dry)
    else:
        print("\n  [SKIP] Database schema init")

    # ── Step 6: Upload secrets ────────────────────────────────────────────────
    if not args.skip_secrets:
        step_secrets(args.stack, args.project, dry)
    else:
        print("\n  [SKIP] Secret uploads")

    # ── Step 7: Build + push Docker images ───────────────────────────────────
    if not args.skip_build:
        step_build(args.stack, dry)
    else:
        print("\n  [SKIP] Docker build + push")

    # ── Step 8: Pulumi up phase 2 (full — enable Cloud Run) ──────────────────
    if not args.skip_pulumi:
        step_pulumi_up_full(args.stack, dry)
    else:
        print("\n  [SKIP] Pulumi (phase 2)")

    # ── Step 9: Verify ────────────────────────────────────────────────────────
    if not args.skip_verify:
        step_verify(args.stack, dry)
    else:
        print("\n  [SKIP] Verification")

    # ── Done ──────────────────────────────────────────────────────────────────
    print(f"\n{'='*62}")
    if dry:
        print("  DRY RUN complete — no changes were made.")
    else:
        print("  GCP setup COMPLETE.")
        print()
        print("  Next steps:")
        print("    1. Review 7+ Gmail drafts and send PPA invoices")
        print("    2. Enable pgvector: python scripts/cloud-sql-proxy.py start")
        print("       then: CREATE EXTENSION IF NOT EXISTS vector; on each DB")
        print("    3. Run infra-check: python modules/infra-check/scripts/run-infra-check.py")
        print(f"    4. Open dashboard: python deploy.py --stack {args.stack} --cloud gcp --action verify")
    print(f"{'='*62}\n")

if __name__ == "__main__":
    main()
