#!/usr/bin/env python3
"""
deploy.py — Cross-platform deployment CLI.

Usage:
    python deploy.py --stack your-tenant   --cloud gcp --action up        # pulumi up (provision infra)
    python deploy.py --stack your-tenant   --cloud gcp --action build     # docker build + push to AR
    python deploy.py --stack your-tenant   --cloud gcp --action secrets   # upload credential files
    python deploy.py --stack your-tenant   --cloud gcp --action verify    # health checks + DB access
    python deploy.py --stack your-tenant   --cloud gcp --action grants    # ensure+verify sipp_app DB grants
    python deploy.py --stack your-tenant   --cloud gcp --action status    # service state
    python deploy.py --stack your-tenant   --cloud gcp --action halt      # scale dashboard to 0
    python deploy.py --stack your-tenant   --cloud gcp --action resume    # restore dashboard
    python deploy.py --stack your-tenant   --cloud gcp --action all       # up + build + secrets + verify
    python deploy.py --stack your-tenant   --cloud gcp --action reauth    # refresh both gcloud user token + ADC (run when secrets/verify fail with auth errors)
    python deploy.py --stack your-tenant   --cloud gcp --action undeploy  # delete Cloud Run + Scheduler (Cloud SQL preserved)
    python deploy.py --stack your-tenant   --cloud gcp --action destroy   # pulumi destroy (full teardown incl. DB — irreversible)
    python deploy.py --stack acme  --cloud aws --action all   # full AWS deploy (ECR + ECS Fargate + ALB + EventBridge Scheduler)
    python deploy.py --stack acme  --cloud azure --action all # full Azure deploy (ACR + Container Apps + KV)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
INFRA = {
    "gcp":   ROOT / "infra" / "gcp",
    "aws":   ROOT / "infra" / "aws",
    "azure": ROOT / "infra" / "azure",
}

# ── Helpers ───────────────────────────────────────────────────────────────────

# ── Deploy identity (owner decision 2026-08-14, superseding the 2026-06-12
# "SIPP universe" isolation rule): GCP tooling authenticates as the owner's
# default gcloud identity (see config/local/tenant.json -> gcp_deploy_account /
# docs/internal/DECISIONS.md). The dedicated ~/.config/gcloud-sipp universe is retired;
# a leftover directory is IGNORED so a stale pin can never resurrect the old
# expired credentials. Set CLOUDSDK_CONFIG explicitly to override.
# Since 2026-10-19 that identity is the FALLBACK: a sipp-deployer service-
# account key, when present, is used instead — see _deployer_key_path below.


def _gcp_deploy_account() -> str:
    """The Google account that owns GCP deploys — from tenant config, never
    hardcoded (config/local/tenant.json -> gcp_deploy_account, falling back to
    admin_email). Owner decision 2026-08-14."""
    try:
        from core.config_loader import get_config
        tenant = get_config("tenant") or {}
        return tenant.get("gcp_deploy_account") or tenant.get("admin_email") or ""
    except Exception:
        return ""


def _gcloud_login_cmd(kind: str, account: str = "") -> list[str]:
    """The gcloud login command — ALWAYS with ``--no-launch-browser``.

    The browser-launching form hangs on WSL2 (the supported runtime's normal
    case) and had to be re-diagnosed "time and again" — the canonical fix,
    ``scripts/wsl2-gcloud-auth.py``, existed all along but nothing routed
    through its flag. Unconditional rather than WSL-gated: the copy/paste flow
    works everywhere, and a conditional leaves the hang one undetected
    environment away.
    """
    if kind == "user":
        cmd = ["gcloud", "auth", "login"] + ([account] if account else [])
    elif kind == "adc":
        cmd = ["gcloud", "auth", "application-default", "login"]
    else:
        raise ValueError(f"unknown login kind {kind!r}")
    return cmd + ["--no-launch-browser"]


def _refuse_reauth_without_tty() -> None:
    """Interactive re-auth needs a terminal to paste the code into.

    Without this, a backgrounded/piped deploy sat forever on an invisible
    prompt (2026-08-17: an image build hung mid-recovery this way).
    """
    try:
        interactive = sys.stdin.isatty()
    except Exception:
        interactive = False
    if interactive:
        return
    print(
        "\n  ERROR: GCP credentials are stale and re-auth is interactive, but "
        "this process has no terminal.\n"
        "  Run in a real shell:  python3 scripts/wsl2-gcloud-auth.py\n"
        "  (or: python3 deploy.py --stack <stack> --cloud gcp --action reauth)",
        file=sys.stderr,
    )
    sys.exit(1)


# Set when _ensure_gcp_auth decides to drive the gcloud CLI off the ADC because
# the user credential is awaiting a reauthentication challenge. See the comment
# at the decision point below.
_CLI_TOKEN_FROM_ADC = False
_CLI_TOKEN_EXPIRY: float = 0.0


def _refresh_cli_token_from_adc(force: bool = False) -> None:
    """Mint an ADC access token into CLOUDSDK_AUTH_ACCESS_TOKEN.

    An ADC access token lives about an hour, and a full deploy (docker build +
    push, secrets, pulumi up) routinely runs longer than that — so minting once
    at the top would expire partway through, which is the same "fails halfway"
    failure this whole path exists to avoid. Re-mint whenever the cached token
    is within five minutes of expiry.
    """
    global _CLI_TOKEN_EXPIRY
    if not _CLI_TOKEN_FROM_ADC:
        return
    if not force and time.time() < _CLI_TOKEN_EXPIRY - 300:
        return
    try:
        import google.auth
        import google.auth.transport.requests as _gtr
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        creds.refresh(_gtr.Request())
    except Exception as exc:
        print(f"  ERROR: could not mint a CLI token from the ADC: {exc}",
              file=sys.stderr)
        sys.exit(1)
    os.environ["CLOUDSDK_AUTH_ACCESS_TOKEN"] = creds.token
    expiry = getattr(creds, "expiry", None)
    _CLI_TOKEN_EXPIRY = (
        expiry.timestamp() if expiry is not None else time.time() + 3600
    )


def _gcloud_run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run for a gcloud command, with the delegated token kept fresh.

    Several call sites deliberately bypass run() — secret values go in over
    stdin so they never reach the echoed command line. They still need the
    ADC-delegated CLI token refreshed, and patching only the sites someone
    happened to notice is how the Graph `/me` defect survived (CLAUDE.md:
    "When a Graph defect is found, grep for the shape before closing it").
    One seam, and a guard test that no raw call creeps back in — see
    tests/unit/test_deploy_adc_cli_delegation.py.
    """
    _refresh_cli_token_from_adc()
    return subprocess.run(args, **kwargs)


# ── Deployer service account (owner decision 2026-10-19) ─────────────────────
#
# The operator's user token AND their ADC are both personal Google credentials,
# and both are subject to the Workspace session-length reauth policy. The ADC
# bridge above only helps while ONE of them is alive; measured 2026-10-19 both
# had expired together (ADC last refreshed 10-14), so every unattended caller —
# deploy.py, scripts/cloud-deploy.sh, Cline — fell through to an interactive
# prompt nobody could answer. Same reasoning as the 2026-09-01 decision that
# moved the Cloud SQL proxy onto sipp-runner: a daemon cannot answer a reauth
# challenge, and a service account has no session policy.
#
# sipp-deployer (roles/editor + IAM / Secret Manager admin + token creator) is
# that identity for deploys. When its key is present we drive EVERYTHING off
# it: CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE for the gcloud CLI, and
# GOOGLE_APPLICATION_CREDENTIALS for Pulumi (the GCS state backend and the GCP
# provider) and google-auth. Verified 2026-10-19 under the key: `pulumi stack
# ls`, secrets, `application-default print-access-token` (docker login) and
# `print-identity-token --impersonate-service-account` (the IAP probe).
#
# Resolution — scripts/cloud-deploy.sh applies the same rule, pinned by
# tests/unit/test_deploy_deployer_key.py:
#   SIPP_DEPLOYER_KEY_FILE set and non-empty → that path (relative to repo root)
#   SIPP_DEPLOYER_KEY_FILE set to ""         → opt out; personal credentials
#   unset                                    → credentials/gcp-deployer-key.json
DEPLOYER_KEY_ENV = "SIPP_DEPLOYER_KEY_FILE"
DEFAULT_DEPLOYER_KEY = "credentials/gcp-deployer-key.json"


def _deployer_key_path() -> Path | None:
    """The deployer service-account key to deploy as, or None.

    An explicitly named key that is missing or not a service-account key is
    reported, not silently skipped: the operator asked for it, and quietly
    falling back to a personal credential would surface later as a reauth
    prompt that names the wrong cause.
    """
    raw = os.environ.get(DEPLOYER_KEY_ENV)
    if raw is not None and not raw.strip():
        return None
    explicit = raw is not None
    p = Path(raw.strip() if explicit else DEFAULT_DEPLOYER_KEY).expanduser()
    if not p.is_absolute():
        p = ROOT / p
    if not p.is_file():
        if explicit:
            print(f"  WARN: {DEPLOYER_KEY_ENV}={raw} does not exist — "
                  "falling back to personal gcloud credentials.", file=sys.stderr)
        return None
    try:
        kind = json.loads(p.read_text()).get("type")
    except Exception:
        kind = None
    if kind != "service_account":
        print(f"  WARN: {p} is not a service-account key (type={kind!r}) — "
              "falling back to personal gcloud credentials.", file=sys.stderr)
        return None
    return p


def _use_deployer_key(path: Path) -> bool:
    """Point gcloud, Pulumi and google-auth at the deployer key.

    Refreshes once first, so a revoked or disabled key is reported here rather
    than as a 401 halfway through a half-applied deploy.
    """
    global _CLI_TOKEN_FROM_ADC
    try:
        from google.oauth2 import service_account
        import google.auth.transport.requests as _gtr
        creds = service_account.Credentials.from_service_account_file(
            str(path), scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(_gtr.Request())
    except Exception as exc:
        print(f"  WARN: deployer key {path} could not mint a token ({exc}) — "
              "falling back to personal gcloud credentials.", file=sys.stderr)
        return False
    if path.stat().st_mode & 0o077:
        print(f"  WARN: {path} is readable by other users — chmod 600 it.",
              file=sys.stderr)
    os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] = str(path)
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(path)
    # An inherited access token (cloud-deploy.sh's old ADC bridge, or this
    # process's own) outranks the credential file in gcloud — drop it, and
    # stop re-minting one.
    os.environ.pop("CLOUDSDK_AUTH_ACCESS_TOKEN", None)
    _CLI_TOKEN_FROM_ADC = False
    print(f"  GCP: deploying as {creds.service_account_email} "
          f"(deployer key; no reauth needed)")
    return True


def _ensure_gcp_auth(allow_deployer_key: bool = True) -> None:
    """Make sure GCP calls have a working credential.

    Prefers the deployer service-account key (see above), which never needs a
    reauth. Without one, falls back to the operator's two personal credential
    stores, which expire independently:
      credentials.db                       — user token  (gcloud auth login)
      application_default_credentials.json — ADC token   (gcloud auth application-default login)
    deploy.py subprocesses use the ADC; `gcloud auth login` alone does NOT fix them.

    ``allow_deployer_key=False`` is `--action reauth`: the operator asked to
    refresh THEIR credentials, so the service account must not answer for them.
    """
    if allow_deployer_key:
        key = _deployer_key_path()
        if key is not None and _use_deployer_key(key):
            return

    # ── 1. Check ADC via google-auth library ─────────────────────────────────
    adc_ok = False
    try:
        import google.auth
        import google.auth.transport.requests as _gtr
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        creds.refresh(_gtr.Request())
        adc_ok = True
    except Exception:
        pass

    # ── 2. Check user token via gcloud auth print-access-token ───────────────
    # Deliberately raw subprocess.run, and deliberately with
    # CLOUDSDK_AUTH_ACCESS_TOKEN stripped: this probes the real credential
    # store. Once the ADC delegation below exports that variable, gcloud simply
    # echoes it back and exits 0, so a delegated process asking this question a
    # second time would be told the stale credential is healthy — a check that
    # confirms itself and measures nothing.
    # The credential-file override is stripped for the same reason: under it
    # gcloud answers as the deployer service account.
    _probe_env = {k: v for k, v in os.environ.items()
                  if k not in ("CLOUDSDK_AUTH_ACCESS_TOKEN",
                               "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE")}
    user_ok = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        capture_output=True, env=_probe_env,
    ).returncode == 0

    if adc_ok and user_ok:
        return  # both valid — nothing to do

    # ── 2b. Stale user token but healthy ADC: drive the CLI off the ADC ──────
    #
    # This is NOT an ordinary expiry. Google Cloud session control (a Workspace
    # org policy) periodically demands a REAUTHENTICATION challenge, and only
    # gcloud's own credential store carries that requirement:
    #
    #   ERROR: (gcloud.auth.print-access-token) There was a problem refreshing
    #   your current auth tokens: Reauthentication failed. cannot prompt during
    #   non-interactive execution.
    #
    # ADC is not challenged the same way, so it refreshes cleanly at the very
    # same moment — measured 2026-08-17, when a deploy died here mid-session.
    #
    # The obvious "fix" is to skip the check when ADC is valid. That is wrong:
    # ~25 gcloud CLI calls run across build/secrets/up (secrets, run, scheduler,
    # storage, sql, iap, compute), so skipping only moves the failure from the
    # first second into the middle of a half-applied deploy. Supplying a working
    # credential is a different thing — CLOUDSDK_AUTH_ACCESS_TOKEN makes the CLI
    # use a token we mint from the ADC, same identity, same cloud-platform scope.
    # Verified end to end, including `gcloud auth print-identity-token
    # --impersonate-service-account` for the IAP probe, which also succeeds.
    if adc_ok and not user_ok:
        global _CLI_TOKEN_FROM_ADC
        _CLI_TOKEN_FROM_ADC = True
        _refresh_cli_token_from_adc(force=True)
        print("\n" + "=" * 60)
        print("  gcloud user token needs reauthentication (session policy);")
        print("  ADC is healthy — driving the gcloud CLI off the ADC instead.")
        print("  Deploy continues unattended. To clear the reauth prompt itself,")
        print("  run scripts/wsl2-gcloud-auth.py in a terminal at your leisure.")
        print("=" * 60 + "\n")
        return

    print("\n" + "=" * 60)
    print("  GCP credentials need refreshing")
    if not user_ok:
        print("  ✗ User token expired  (credentials.db)")
    if not adc_ok:
        print("  ✗ ADC token expired   (application_default_credentials.json)")
    print("=" * 60)

    # Interactive from here on. The copy/paste flow needs a terminal to paste
    # the code back into; a backgrounded pipeline must fail loudly instead of
    # sitting forever on a prompt nobody can see (which is exactly how the
    # 2026-08-17 image build hung).
    _refuse_reauth_without_tty()

    steps = (not user_ok) + (not adc_ok)
    step  = 0

    if not user_ok:
        step += 1
        print(f"\n  Step {step}/{steps} — Re-authenticate user account")
        print("  (copy the URL into any browser, then paste the code back here)")
        account = _gcp_deploy_account()
        r = subprocess.run(_gcloud_login_cmd("user", account=account))
        if r.returncode != 0:
            print("  ERROR: gcloud auth login failed — aborting.", file=sys.stderr)
            sys.exit(1)

    if not adc_ok:
        step += 1
        print(f"\n  Step {step}/{steps} — Refresh Application Default Credentials")
        print("  (copy the URL into any browser, then paste the code back here)")
        r = subprocess.run(_gcloud_login_cmd("adc"))
        ok = r.returncode == 0
        if not ok:
            print("  ERROR: ADC login failed — aborting.", file=sys.stderr)
            sys.exit(1)
        # Update GOOGLE_APPLICATION_CREDENTIALS in current process so subsequent
        # gcloud subprocesses in this run pick up the new token immediately.
        _cfg_dir = Path(os.environ.get("CLOUDSDK_CONFIG") or (Path.home() / ".config" / "gcloud"))
        adc_path = _cfg_dir / "application_default_credentials.json"
        if adc_path.exists():
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(adc_path)

    print("\n  ✓ GCP credentials refreshed — continuing.\n")


def run(cmd: list[str], cwd: Path = ROOT, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    # Keep the delegated CLI token fresh across a long deploy. No-op unless
    # _ensure_gcp_auth put us in ADC-delegated mode.
    if cmd and str(cmd[0]) == "gcloud":
        _refresh_cli_token_from_adc()
    print(f"  $ {' '.join(str(c) for c in cmd)}")
    result = subprocess.run(cmd, cwd=cwd, **kwargs)
    if check and result.returncode != 0:
        print(f"  ERROR: exit {result.returncode}", file=sys.stderr)
        sys.exit(result.returncode)
    return result

def pulumi(args: list[str], stack: str, cloud: str) -> subprocess.CompletedProcess:
    return run(["pulumi"] + args + ["--stack", stack], cwd=INFRA[cloud])

def pulumi_output(key: str, stack: str, cloud: str) -> str | None:
    r = run(["pulumi", "stack", "output", key, "--stack", stack, "--json"],
            cwd=INFRA[cloud], check=False, capture_output=True, text=True)
    if r.returncode == 0:
        try:
            val = json.loads(r.stdout.strip())
            if val is not None:
                return val
        except Exception:
            if r.stdout.strip():
                return r.stdout.strip()
    # Fallback 1: pulumi config get (works when logged in but output not yet refreshed)
    r2 = run(["pulumi", "config", "get", f"sipp:{key}", "--stack", stack],
             cwd=INFRA[cloud], check=False, capture_output=True, text=True)
    if r2.returncode == 0 and r2.stdout.strip():
        return r2.stdout.strip()
    # Fallback 2: read Pulumi.{stack}.yaml directly — no pulumi login required.
    # Use regex so PyYAML is not required.
    import re as _re
    stack_yaml = INFRA[cloud] / f"Pulumi.{stack}.yaml"
    if stack_yaml.exists():
        try:
            text = stack_yaml.read_text(encoding="utf-8")
            m = _re.search(
                rf"^\s*sipp:{_re.escape(key)}\s*:\s*[\"']?([^\"'\n]+?)[\"']?\s*$",
                text, _re.MULTILINE,
            )
            if m:
                return m.group(1).strip()
        except Exception:
            pass
    return None

def _stack_has_resources(stack: str, cloud: str) -> bool:
    """True when the Pulumi stack already has provisioned resources.

    `action_all`'s Phase 1 sets `skipCloudRun=true` to bootstrap a stack whose
    compute layer can't exist yet (no image built). Pulumi's declarative diff
    reads that as "the desired state has zero compute resources" and DELETES
    them if they already exist — measured 2026-08-15: running `--action all`
    against the already-live `acme` stack deleted 31 resources (the entire
    load balancer chain, all IAP bindings, and every one of the 22 Cloud
    Scheduler triggers) before `deletion_protection` stopped it from taking
    the Cloud Run Service/Jobs too. Phase 1 must only run this way against a
    genuinely empty stack — this is that check.
    """
    r = run(["pulumi", "stack", "export", "--stack", stack],
            cwd=INFRA[cloud], check=False, capture_output=True, text=True)
    if r.returncode != 0:
        # Can't tell — assume existing infra and take the safe (non-deleting) path.
        return True
    try:
        resources = json.loads(r.stdout).get("deployment", {}).get("resources", [])
    except Exception:
        return True
    # The root stack resource (and sometimes a provider or two) always exist
    # in an otherwise-empty stack; real infra means well beyond a handful.
    return len(resources) > 3

def _refuse_if_bootstrap_preview_deletes(stack: str, cloud: str) -> None:
    """Preview the skipCloudRun=true bootstrap `up` and refuse to apply if it
    would delete anything.

    Belt-and-suspenders alongside `_stack_has_resources`: Phase 1 exists only
    to bootstrap a stack that has nothing yet, so its preview should contain
    zero deletes. If it ever shows one anyway — the emptiness check above was
    wrong, a resource was renamed, whatever the reason — that is exactly the
    failure mode that deleted the load balancer, IAP bindings, and all 22
    Cloud Scheduler triggers on 2026-08-15. Abort loudly instead of silently
    deleting production infrastructure.
    """
    r = run(["pulumi", "preview", "--json", "--config", "sipp:skipCloudRun=true",
             "--stack", stack],
            cwd=INFRA[cloud], check=False, capture_output=True, text=True)
    if r.returncode != 0:
        # Preview itself failed — let the real `up` surface the real error.
        return
    try:
        plan = json.loads(r.stdout)
    except Exception:
        return
    deletes = [step for step in plan.get("steps", [])
               if step.get("op") in ("delete", "delete-replaced")]
    if deletes:
        urns = sorted({s.get("urn", "?").rsplit("::", 1)[-1] for s in deletes})
        print(f"\n  REFUSING: the skipCloudRun=true bootstrap preview would DELETE "
              f"{len(deletes)} resource(s): {', '.join(urns)}", file=sys.stderr)
        print("  This should never happen on a fresh stack. The stack already has "
              "infrastructure — run `--action up` (not `all`) instead.", file=sys.stderr)
        sys.exit(1)

def _refuse_if_preview_deletes(stack: str, cloud: str,
                               allow_deletes: bool = False) -> None:
    """Preview a live-stack `pulumi up` and refuse to apply any deletion.

    The general-case companion to `_refuse_if_bootstrap_preview_deletes`
    (which guards only the skipCloudRun bootstrap): a plain `--action up`
    used to run `pulumi up --yes` with NO delete guard, and the reference
    incident is documented below — 31 resources deleted from the live `acme`
    stack on 2026-08-15 before deletion_protection stopped it.

    Differences from the bootstrap guard, both deliberate:
      * `replace`/`create-replacement` count as deletions — a replace IS a
        delete, and deletion_protection was the only thing that saved the
        Cloud Run service in the incident.
      * a FAILED preview refuses instead of proceeding. The bootstrap guard
        may be lenient because a genuinely-empty stack has nothing to lose;
        flying blind into `--yes` on a live production stack does.

    `--allow-deletes` is the sanctioned override; it still prints the full
    destructive plan so the deletion is on the record.
    """
    _DESTRUCTIVE = {"delete", "delete-replaced", "replace", "create-replacement"}
    r = run(["pulumi", "preview", "--json", "--stack", stack],
            cwd=INFRA[cloud], check=False, capture_output=True, text=True)
    if r.returncode != 0:
        print("\n  REFUSING `pulumi up`: the preview itself failed, so the "
              "plan cannot be inspected for deletions.", file=sys.stderr)
        print(f"  Run `pulumi preview --stack {stack}` in {INFRA[cloud]} to "
              "see the error, or pass --allow-deletes to proceed anyway.",
              file=sys.stderr)
        print(f"  preview stderr: {(r.stderr or '').strip()[-500:]}", file=sys.stderr)
        sys.exit(1)
    try:
        plan = json.loads(r.stdout)
    except Exception:
        print("\n  REFUSING `pulumi up`: preview output was not parseable "
              "JSON — cannot verify the plan is deletion-free. Pass "
              "--allow-deletes to proceed anyway.", file=sys.stderr)
        sys.exit(1)
    destructive = [s for s in plan.get("steps", [])
                   if s.get("op") in _DESTRUCTIVE]
    if not destructive:
        return
    stream = sys.stdout if allow_deletes else sys.stderr
    print(f"\n  {'PROCEEDING WITH' if allow_deletes else 'REFUSING'}: this up "
          f"would perform {len(destructive)} destructive operation(s):",
          file=stream)
    for s in destructive:
        print(f"    {s.get('op'):20} {s.get('urn', '?').rsplit('::', 1)[-1]}",
              file=stream)
    if allow_deletes:
        print("  (--allow-deletes was passed — the plan above is the record "
              "of what was sanctioned)", file=stream)
        return
    print("\n  On 2026-08-15 an unguarded up deleted 31 resources from the "
          "live stack (LB chain, IAP bindings, all 22 scheduler triggers). "
          "If these deletions are intended, re-run with --allow-deletes.",
          file=sys.stderr)
    sys.exit(1)


def section(title: str) -> None:
    print(f"\n{'='*60}\n  {title}\n{'='*60}")


def _gcp_image_digest(registry: str, name: str) -> str | None:
    """Resolve the current digest of <registry>/<name>:latest in Artifact Registry.

    Returns a "sha256:..." string, or None if the image does not exist yet.
    """
    r = run(["gcloud", "artifacts", "docker", "images", "describe",
             f"{registry}/{name}:latest", "--format=value(image_summary.digest)"],
            check=False, capture_output=True, text=True)
    digest = (r.stdout or "").strip()
    return digest if digest.startswith("sha256:") else None


def unsupported(action: str, cloud: str, supported: str) -> None:
    """Fail fast on cloud/action combinations this deployer does not support."""
    print(f"ERROR: action '{action}' is not supported for cloud={cloud} (supported: {supported})",
          file=sys.stderr)
    sys.exit(2)


def _azure_start_bootstrap_job(stack: str, fatal: bool = True,
                               timeout_s: int = 2100, poll_s: int = 15) -> None:
    """Run the sipp-db-bootstrap job inside Azure and WAIT for its outcome.

    The bootstrap job runs the vector extension, sipp_app/sipp_readonly roles,
    db_migrate.py upgrade head, grants and verify_migration_state inside the
    Azure network. `az containerapp job start` returning 0 only means an
    execution was CREATED — reporting that as success let a failed migration
    chain masquerade as a completed deploy, so this polls the execution to a
    terminal state and propagates failure.
    """
    import time as _time
    rg = pulumi_output("resourceGroup", stack, "azure")
    if not rg:
        print("  ERROR: resourceGroup output not found — run `pulumi up` first", file=sys.stderr)
        sys.exit(1)
    r = run(["az", "containerapp", "job", "start", "--name", "sipp-db-bootstrap",
             "--resource-group", rg, "--query", "name", "-o", "tsv"],
            check=False, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"  ERROR: sipp-db-bootstrap job failed to start\n  {(r.stderr or '').strip()}",
              file=sys.stderr)
        if fatal:
            sys.exit(r.returncode)
        return
    execution = (r.stdout or "").strip()
    print(f"  sipp-db-bootstrap execution {execution or '?'} started — waiting for completion...")

    status = "Unknown"
    deadline = _time.monotonic() + timeout_s
    while _time.monotonic() < deadline:
        # subprocess directly — run() echoes each command, and a 25-minute
        # poll loop would bury the deploy log.
        q = subprocess.run(
            ["az", "containerapp", "job", "execution", "show",
             "--name", "sipp-db-bootstrap", "--resource-group", rg,
             "--job-execution-name", execution,
             "--query", "properties.status", "-o", "tsv"],
            capture_output=True, text=True)
        status = (q.stdout or "").strip() or "Unknown"
        if status in ("Succeeded", "Failed", "Stopped", "Degraded"):
            break
        _time.sleep(poll_s)

    if status == "Succeeded":
        print("  sipp-db-bootstrap Succeeded (migrations + grants + readonly role + schema verify).")
        return
    print(f"  ERROR: sipp-db-bootstrap finished with status {status} — check the job "
          f"logs (az containerapp job logs show / Log Analytics).", file=sys.stderr)
    if fatal:
        sys.exit(1)



def _aws_start_bootstrap_task(stack: str, fatal: bool = True,
                              timeout_s: int = 2400, poll_s: int = 20) -> None:
    """Run the sipp-db-bootstrap task inside the VPC and WAIT for its outcome.

    The bootstrap task runs the database creation, vector extension, roles,
    db_migrate.py upgrade head, grants, readonly role and verify_migration_state
    inside the VPC (RDS is not publicly reachable). `aws ecs run-task` returning
    0 only means an execution was CREATED — reporting that as success would let
    a failed migration chain masquerade as a completed deploy, so this polls
    describe-tasks to a terminal state (STOPPED) and propagates container
    exit codes (PR #126's "polled to a terminal state" lesson).
    """
    import time as _time
    cluster = pulumi_output("ecsClusterArn", stack, "aws")
    task_def = pulumi_output("dbBootstrapTaskDefinitionArn", stack, "aws")
    region = pulumi_output("region", stack, "aws") or "us-east-1"
    if not cluster or not task_def:
        print("  ERROR: ecsClusterArn/dbBootstrapTaskDefinitionArn outputs not "
              "found — run `pulumi up` first", file=sys.stderr)
        sys.exit(1)
    # awsvpc networkMode REQUIRES a network configuration on run-task — without
    # it ECS rejects the call (live finding 2026-08-14: no bootstrap task ever
    # started because this was missing). Subnets are the private subnets, the
    # SG is the ECS task SG. `pulumi stack output --json` returns a parsed list
    # (NOT a JSON string) — the json.loads fallback double-nested it into
    # subnets=[['...']] which ECS also rejects (live finding, same day).
    subnets = pulumi_output("subnetIds", stack, "aws")
    sg = pulumi_output("securityGroupId", stack, "aws")
    net_config = None
    if subnets:
        if isinstance(subnets, str):
            try:
                subnet_list = ",".join(json.loads(subnets))
            except Exception:
                subnet_list = str(subnets)
        else:
            subnet_list = ",".join(str(s) for s in subnets)
        net_config = (
            f"awsvpcConfiguration={{subnets=[{subnet_list}],"
            f"securityGroups=[{sg or ''}],assignPublicIp=DISABLED}}"
        )
    r = run(["aws", "ecs", "run-task", "--cluster", cluster,
             "--task-definition", task_def,
             "--launch-type", "FARGATE", "--count", "1",
             "--region", region,
             "--network-configuration", net_config,
             "--query", "tasks[0].taskArn", "--output", "text"],
            check=False, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"  ERROR: sipp-db-bootstrap task failed to start\n  {(r.stderr or '').strip()}",
              file=sys.stderr)
        if fatal:
            sys.exit(r.returncode)
        return
    task_arn = (r.stdout or "").strip()
    print(f"  sipp-db-bootstrap task {task_arn or '?'} started — waiting for completion...")

    status = "UNKNOWN"
    exit_codes: list[int | None] = []
    stop_code = ""
    deadline = _time.monotonic() + timeout_s
    while _time.monotonic() < deadline:
        # subprocess directly — run() echoes each command, and a 40-minute
        # poll loop would bury the deploy log.
        q = subprocess.run(
            ["aws", "ecs", "describe-tasks", "--cluster", cluster,
             "--tasks", task_arn, "--region", region,
             "--query", "tasks[0]", "--output", "json"],
            capture_output=True, text=True)
        try:
            task = json.loads(q.stdout or "{}") or {}
        except Exception:
            task = {}
        status = task.get("lastStatus") or status
        if status == "STOPPED":
            stop_code = task.get("stopCode") or ""
            exit_codes = [c.get("exitCode") for c in task.get("containers", [])]
            break
        _time.sleep(poll_s)

    ok = status == "STOPPED" and stop_code == "EssentialContainerExited" \
        and all(ec == 0 for ec in exit_codes if ec is not None)
    if ok:
        print("  sipp-db-bootstrap Succeeded (databases + vector + migrations + "
              "grants + readonly role + schema verify).")
        return
    print(f"  ERROR: sipp-db-bootstrap finished with status {status} "
          f"(stopCode={stop_code or '?'}, container exit codes={exit_codes or '?'}) — "
          "check CloudWatch logs for the task.", file=sys.stderr)
    if fatal:
        sys.exit(1)


def _acr_image_digest(registry: str, name: str) -> str | None:
    """Digest of the :latest tag in an ACR repo (az acr manifest show-metadata)."""
    r = run(["az", "acr", "manifest", "show-metadata",
             "--registry", registry, "--name", f"{name}:latest",
             "--query", "digest", "-o", "tsv"],
            check=False, capture_output=True, text=True)
    digest = (r.stdout or "").strip()
    return digest if digest.startswith("sha256:") else None


def _ecr_image_digest(repo_url: str, region: str) -> str | None:
    """Digest of the :latest tag in an ECR repo (aws ecr describe-images)."""
    name = repo_url.rsplit("/", 1)[-1]
    r = run(["aws", "ecr", "describe-images", "--repository-name", name,
             "--image-ids", "imageTag=latest", "--region", region,
             "--query", "imageDetails[0].imageDigest", "--output", "text"],
            check=False, capture_output=True, text=True)
    digest = (r.stdout or "").strip()
    return digest if digest.startswith("sha256:") else None


def pin_image_digests(stack: str, cloud: str) -> None:
    """Pin the freshly-pushed image digests into stack config before `pulumi up`.

    Cloud Run/Jobs reference the mutable :latest tag, so a code-only rebuild does
    not change the pulumi spec and no new revision is rolled. Resolving the digest
    of :latest and writing it to sipp:{dashboard,jobs}ImageDigest makes the next
    `pulumi up` see a real diff and deploy the new image. No-op if the images do
    not exist yet (e.g. first-deploy phase before build).
    """
    if cloud == "gcp":
        region = pulumi_output("region", stack, cloud) or "us-central1"
        project_id = pulumi_output("projectId", stack, cloud)
        if not project_id:
            return
        registry = f"{region}-docker.pkg.dev/{project_id}/sipp"
        for name, key in (("dashboard", "dashboardImageDigest"), ("jobs", "jobsImageDigest")):
            digest = _gcp_image_digest(registry, name)
            if digest:
                pulumi(["config", "set", f"sipp:{key}", digest], stack, cloud)
                print(f"  pinned {name} image -> {digest}")
            else:
                print(f"  {name}:latest not found yet — leaving digest unset (falls back to :latest)")
        return
    if cloud == "azure":
        acr = pulumi_output("acrLoginServer", stack, cloud)
        if not acr:
            print("  ACR login server output not found — skipping digest pinning")
            return
        for name, key in (("dashboard", "dashboardImageDigest"), ("jobs", "jobsImageDigest")):
            digest = _acr_image_digest(acr, name)
            if digest:
                pulumi(["config", "set", f"sipp:{key}", digest], stack, cloud)
                print(f"  pinned {name} image -> {digest}")
            else:
                print(f"  {name}:latest not found yet — leaving digest unset (falls back to :latest)")
        return
    if cloud == "aws":
        region = pulumi_output("region", stack, cloud) or "us-east-1"
        for output, key in (("ecrRepoDashboard", "dashboardImageDigest"),
                            ("ecrRepoJobs", "jobsImageDigest")):
            repo_url = pulumi_output(output, stack, cloud)
            if not repo_url:
                print(f"  {output} output not found — skipping digest pinning")
                continue
            digest = _ecr_image_digest(repo_url, region)
            if digest:
                pulumi(["config", "set", f"sipp:{key}", digest], stack, cloud)
                print(f"  pinned {key} image -> {digest}")
            else:
                print(f"  {repo_url.rsplit('/', 1)[-1]}:latest not found yet — "
                      "leaving digest unset (falls back to :latest)")
        return
    print(f"  image digest pinning not supported for cloud={cloud}")


def _proxy_port() -> str:
    """The production Cloud SQL proxy's port (db.connection owns it; not 5432)."""
    from db.connection import cloud_sql_proxy_port
    return str(cloud_sql_proxy_port())


def _ensure_proxy() -> bool:
    """Start the Cloud SQL proxy on 127.0.0.1:_proxy_port() if not running.

    Required for the DB grant/verify steps, which connect locally through it.
    """
    r = run([sys.executable, str(ROOT / "scripts" / "cloud-sql-proxy.py"), "ensure"],
            check=False)
    return r.returncode == 0


def _gcp_secret_value(project_id: str | None, secret_name: str) -> str:
    """Latest version of a Secret Manager secret, or "" when unreadable.

    subprocess directly (not run()) so the value never reaches the deploy log.
    """
    if not project_id:
        return ""
    p = _gcloud_run(
        ["gcloud", "secrets", "versions", "access", "latest",
         f"--secret={secret_name}", f"--project={project_id}"],
        capture_output=True)
    return p.stdout.decode("utf-8", "replace").rstrip("\n") if p.returncode == 0 else ""


def _real_secret(value: str) -> bool:
    """A usable secret value: present and not the 2026-06-12 "placeholder"
    sentinel that once overwrote the real DB passwords."""
    return bool(value.strip()) and value.strip() != "placeholder"


def _gcp_latest_secret_mtime_epoch_secs(
    project_id: str | None, secret_name: str
) -> int | None:
    """Epoch seconds of the newest version of a Secret Manager secret, or None
    when unreadable.

    Feeds the ``action_secrets`` skip-guard: uploading a local credential file
    over a secret whose newest version is NEWER clobbers a live token with a
    stale one. That exact clobber killed the QBO refresh chain (run #1362) —
    an infra-check job rotated the token and wrote it back to Secret Manager,
    then a deploy re-uploaded the stale local ``qbo-creds.json`` over it.
    """
    verified, epoch = _gcp_latest_secret_version_epoch(project_id, secret_name)
    return epoch if verified else None


def _gcp_latest_secret_version_epoch(
    project_id: str | None, secret_name: str
) -> tuple[bool, int | None]:
    """(verified, epoch_seconds) for a secret's newest version.

    ``verified`` is False when the lookup itself FAILED, and the caller must
    then refuse to upload: "I could not check" is not "it is safe to clobber".
    The previous single-value form could not express that difference — every
    failure collapsed to None, and the call site read None as "no newer cloud
    version", so the guard FAILED OPEN and uploaded anyway.

    It failed on every invocation: the secret is a POSITIONAL argument to
    `gcloud secrets versions list`, and this passed it as `--secret=`, so gcloud
    exited non-zero with "unrecognized arguments" every time. The guard added in
    PR #151 therefore never once fired, and a deploy on 2026-09-01 clobbered the
    live QBO refresh token with a week-old local copy — the exact failure it was
    written to prevent.

    ``(True, None)`` means "nothing to clobber": the secret exists with no
    versions yet, or does not exist at all (Pulumi/the upload path creates it).
    """
    if not project_id:
        return False, None
    p = _gcloud_run(
        ["gcloud", "secrets", "versions", "list", secret_name,
         f"--project={project_id}", "--sort-by=~createTime", "--limit=1",
         "--format=value(createTime.date(%s))"],
        capture_output=True)
    if p.returncode != 0:
        err = (p.stderr or b"").decode("utf-8", "replace")
        if "NOT_FOUND" in err or "was not found" in err:
            return True, None
        return False, None
    raw = p.stdout.decode("utf-8", "replace").strip()
    if not raw:
        return True, None
    try:
        return True, int(float(raw))
    except ValueError:
        return False, None


# Secrets the dashboard cannot boot (or authenticate DDL) without. Everything
# else may legitimately be empty — the adapters treat empty as no-credentials.
_GCP_BOOT_SECRETS = [
    "db-password", "db-postgres-password", "db-readonly-password",
    "dashboard-secret-key", "dashboard-api-key", "gemini-api-key",
]


def _gcp_iap_audience(stack: str, project_id: str | None) -> str:
    """The JWT audience IAP will accept for programmatic access.

    Google-managed IAP OAuth exposes NO client id (backend oauth2ClientId is
    empty — measured 2026-08-14), and the OAuth Admin APIs that could mint an
    IAP client were shut down 2026-03. The supported path is a standard OAuth
    client (console-created, an owner step) registered as a PROGRAMMATIC
    client on the IAP settings; its id lives in stack config
    sipp:iapProgrammaticClientId (IAP_CLIENT_ID env overrides). Falls back to
    the backend's oauth2ClientId for deployments with a legacy custom client.
    """
    aud = os.environ.get("IAP_CLIENT_ID", "").strip()
    if aud:
        return aud
    r = run(["pulumi", "config", "get", "sipp:iapProgrammaticClientId",
             "--stack", stack],
            cwd=INFRA["gcp"], check=False, capture_output=True, text=True)
    aud = (r.stdout or "").strip() if r.returncode == 0 else ""
    if aud:
        return aud
    r = _gcloud_run(
        ["gcloud", "compute", "backend-services", "describe",
         "sipp-dashboard-backend", "--global", f"--project={project_id}",
         "--format=value(iap.oauth2ClientId)"],
        capture_output=True, text=True)
    return (r.stdout or "").strip()


def _gcp_ensure_programmatic_client(project_id: str | None, client_id: str) -> None:
    """Idempotently register the client id in the backend's IAP
    programmaticClients allowlist so IAP accepts it as a JWT audience."""
    import tempfile
    body = ("accessSettings:\n  oauthSettings:\n"
            f"    programmaticClients: [\"{client_id}\"]\n")
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        f.write(body)
        path = f.name
    r = _gcloud_run(
        ["gcloud", "iap", "settings", "set", path, f"--project={project_id}",
         "--resource-type=compute", "--service=sipp-dashboard-backend"],
        capture_output=True, text=True)
    os.unlink(path)
    if r.returncode != 0:
        print(f"  WARN: could not set IAP programmaticClients: "
              f"{(r.stderr or '').strip()[:200]}")


def _gcp_iap_token(project_id: str | None, stack: str = "") -> str:
    """ID token that passes IAP, minted by impersonating the runner SA.

    The SA holds roles/iap.httpsResourceAccessor (infra) and the deployer
    holds roles/iam.serviceAccountTokenCreator on it (gcp-setup.py).
    subprocess directly — a bearer token must never reach the deploy log.
    """
    if not project_id:
        return ""
    client_id = _gcp_iap_audience(stack, project_id)
    if not client_id:
        print("  No IAP audience available. Owner step: create a standard "
              "OAuth client id (console -> APIs & Services -> Credentials), "
              "then `pulumi config set sipp:iapProgrammaticClientId <id>` — "
              "verify registers it with IAP automatically.")
        return ""
    _gcp_ensure_programmatic_client(project_id, client_id)
    sa_email = f"sipp-runner@{project_id}.iam.gserviceaccount.com"
    p = _gcloud_run(
        ["gcloud", "auth", "print-identity-token",
         f"--impersonate-service-account={sa_email}",
         f"--audiences={client_id}", "--include-email"],
        capture_output=True, text=True)
    if p.returncode != 0:
        print(f"  could not mint IAP token: {(p.stderr or '').strip().splitlines()[-1] if p.stderr else 'unknown'}")
        return ""
    return (p.stdout or "").strip()


def _gcp_iap_health_probe(stack: str, cloud: str, project_id: str | None,
                          timeout_s: int = 240) -> bool:
    """GET https://<dashboardDomain>/health through the LB + IAP; require 200
    and a non-stale build. Polls — a fresh LB/cert needs warm-up time."""
    import time as _time
    import urllib.request

    domain = pulumi_output("dashboardDomain", stack, cloud)
    if not domain:
        print("  dashboardDomain not in stack output — nothing to probe")
        return False
    token = _gcp_iap_token(project_id, stack)
    if not token:
        return False
    deadline = _time.monotonic() + timeout_s
    last_err = ""
    while _time.monotonic() < deadline:
        try:
            req = urllib.request.Request(
                f"https://{domain}/health",
                headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read()
                print(f"  https://{domain}/health -> {resp.status}")
                if resp.status == 200:
                    try:
                        stale = (json.loads(body).get("build") or {}).get("stale")
                    except Exception:
                        stale = None
                    if stale is True:
                        # stale is True only when both SHAs are known and
                        # differ — a definite wrong-image signal, never "unknown".
                        print("  build.stale=true — the serving image predates HEAD")
                        return False
                    return True
        except Exception as e:
            last_err = str(e)
        _time.sleep(15)
    print(f"  /health never returned 200 within {timeout_s}s"
          + (f" (last error: {last_err})" if last_err else ""))
    return False


def _gcp_assert_boot_secrets(project_id: str | None) -> None:
    """Refuse the full `pulumi up` while a boot-critical secret is empty or
    still the "placeholder" sentinel. Deploying anyway produces a revision
    that fails its startup probe (dashboard hard-requires the keys) or a
    cold-start migrate that cannot authenticate — failures that surface far
    from their cause. Fail here, with the fix, instead."""
    bad = [s for s in _GCP_BOOT_SECRETS
           if not _real_secret(_gcp_secret_value(project_id, s))]
    if bad:
        print("\n  ERROR: boot-critical secrets are empty or 'placeholder':",
              file=sys.stderr)
        for s in bad:
            print(f"    {s}", file=sys.stderr)
        print("  Fix: export the values (see _GCP_VALUE_SECRETS) and run "
              "`deploy.py gcp --action secrets`, then retry.", file=sys.stderr)
        sys.exit(1)


def action_grants(stack: str, cloud: str, fatal: bool = True) -> None:
    """Ensure the app DB user can read every table in all databases, then verify.

    Idempotent and safe to run repeatedly — including after a backup/restore,
    which resets table ownership/privileges. Delegates to scripts/grant_db_access.py.
    """
    section("GRANT + VERIFY DB ACCESS")
    if cloud == "azure":
        _azure_start_bootstrap_job(stack, fatal=fatal)
        return
    if cloud == "aws":
        # Grants run INSIDE the sipp-db-bootstrap task (the only thing with
        # in-VPC DB access). Launching them here would execute the bootstrap a
        # second time in --action all — the W10 double-execution lesson.
        # --action migrate is the bootstrap launch point on AWS.
        print("  (DB grants run inside the sipp-db-bootstrap ECS task — see --action migrate)")
        return
    if cloud != "gcp":
        print("  (DB grants step is GCP-only; skipped)")
        return
    project_id = pulumi_output("projectId", stack, cloud)
    if not _ensure_proxy():
        msg = "Cloud SQL proxy unavailable — skipping DB grants/verify."
        print(f"  {'ERROR' if fatal else 'WARNING'}: {msg}")
        if fatal:
            sys.exit(1)
        return
    # Pin host/port to the proxy: an inherited DB_HOST=postgres (the compose
    # service name from .env.local) resolved nowhere from this shell — and an
    # inherited DB_PORT=15433 would grant against the LOCAL stack instead.
    env = dict(os.environ, PROJECT_ID=project_id or "",
               DB_HOST="127.0.0.1", DB_PORT=_proxy_port())
    r = run([sys.executable, str(ROOT / "scripts" / "grant_db_access.py")],
            env=env, check=False)
    if r.returncode != 0:
        print("  DB grant/verify reported a problem.")
        if fatal:
            sys.exit(r.returncode)

    # Also ensure the read-only role exists for the MCP DB server
    section("CREATE/VERIFY READ-ONLY DB ROLE")
    r2 = run([sys.executable, str(ROOT / "scripts" / "create_readonly_role.py")],
             env=env, check=False)
    if r2.returncode != 0:
        print("  Read-only role creation reported a problem.")
        if fatal:
            sys.exit(r2.returncode)

# ── Actions ───────────────────────────────────────────────────────────────────

def action_migrate(stack: str, cloud: str, fatal: bool = False) -> None:
    """Apply pending Alembic migrations across all 4 databases.

    Non-fatal by default: a migration failure logs a warning but does not abort
    the deploy. The Cloud Run dashboard container also runs migrations on startup,
    so a transient proxy issue during deploy won't leave production un-migrated.
    """
    section("DB MIGRATIONS (alembic upgrade head)")
    if cloud == "azure":
        _azure_start_bootstrap_job(stack, fatal=fatal)
        return
    if cloud == "aws":
        # The sipp-db-bootstrap ECS task owns the whole chain on AWS (databases,
        # vector, roles, migrate, grants, readonly, verify) because RDS is not
        # publicly reachable — there is no proxy path. Launch and POLL to a
        # terminal state; reporting run-task success alone would let a failed
        # migration masquerade as a completed deploy.
        _aws_start_bootstrap_task(stack, fatal=fatal)
        return
    if cloud != "gcp":
        print("  (DB migrations step is GCP-only; skipped)")
        return
    if not _ensure_proxy():
        msg = "Cloud SQL proxy unavailable — skipping DB migrations."
        print(f"  {'ERROR' if fatal else 'WARNING'}: {msg}")
        if fatal:
            sys.exit(1)
        return
    # Alembic is a DDL path; sipp_app does not own the tables, and a non-owner
    # ALTER silently rolls back (this repo's owner-role trap). Run as postgres,
    # with each role's own password from Secret Manager. Explicit host/port pin
    # the proxy — an inherited DB_PORT=15433 from .env.local would silently
    # migrate the LOCAL stack instead of Cloud SQL.
    project_id = pulumi_output("projectId", stack, cloud)
    ddl_pwd = os.environ.get("DB_DDL_PASSWORD") or _gcp_secret_value(
        project_id, "db-postgres-password")
    app_pwd = os.environ.get("DB_PASSWORD") or _gcp_secret_value(
        project_id, "db-password")
    missing = [n for n, v in [("db-postgres-password", ddl_pwd),
                              ("db-password", app_pwd)] if not _real_secret(v)]
    if missing:
        print(f"  {'ERROR' if fatal else 'WARNING'}: unusable Secret Manager "
              f"value(s) for {', '.join(missing)} — cannot migrate as the owner role.")
        if fatal:
            sys.exit(1)
        return
    env = dict(os.environ,
               PROJECT_ID=project_id or "",
               DB_HOST="127.0.0.1", DB_PORT=_proxy_port(),
               DB_USER="sipp_app", DB_PASSWORD=app_pwd,
               DB_DDL_USER="postgres", DB_DDL_PASSWORD=ddl_pwd)
    r = run([sys.executable, str(ROOT / "scripts" / "db_migrate.py"), "upgrade", "head"],
            env=env, check=False)
    if r.returncode != 0:
        print("  DB migrations reported a problem.")
        if fatal:
            sys.exit(r.returncode)


def _verify_deployed_images(stack: str, cloud: str) -> bool:
    """Confirm the compute is serving the image digests pinned in Pulumi.{stack}.yaml.

    Returns True if all checked resources match. Prints a clear PASS/FAIL for each.
    Called after every `pulumi up` so image-drift bugs are caught immediately rather
    than discovered later when looking at logs.
    """
    if cloud == "aws":
        region = pulumi_output("region", stack, cloud) or "us-east-1"
        ok = True
        for family_key, out_key, label in (
            ("dashboard", "dashboardImageDigest", "dashboard"),
            ("jobs", "jobsImageDigest", "jobs"),
        ):
            expected = pulumi_output(out_key, stack, cloud)
            if not expected:
                print(f"  [SKIP] {label} image digest not pinned — no check performed")
                continue
            # The registered task definition's latest revision carries the image.
            family = f"sipp-{pulumi_output('tenantId', stack, cloud) or 'sipp'}-{family_key}"
            r = run(["aws", "ecs", "describe-task-definition",
                     "--task-definition", family, "--region", region,
                     "--query", "taskDefinition.containerDefinitions[0].image",
                     "--output", "text"],
                    check=False, capture_output=True, text=True)
            actual_image = (r.stdout or "").strip()
            actual_digest = actual_image.split("@")[-1] if "@" in actual_image else actual_image
            if actual_digest == expected:
                print(f"  [PASS] {label}: @ {expected[:23]}...")
            else:
                print(f"  [FAIL] {label}: expected {expected[:23]}...")
                print(f"         got       {actual_digest[:23] if actual_digest else '(none)'}")
                ok = False
        return ok

    if cloud != "gcp":
        return True

    project_id = pulumi_output("projectId", stack, cloud)
    region     = pulumi_output("region",    stack, cloud) or "us-central1"
    ok = True

    # ── Dashboard service ──────────────────────────────────────────────────────
    expected_dash = pulumi_output("dashboardImageDigest", stack, cloud)
    if expected_dash:
        r = run(
            ["gcloud", "run", "services", "describe", "sipp-dashboard",
             f"--region={region}", f"--project={project_id}",
             "--format=value(status.latestReadyRevisionName,spec.template.spec.containers[0].image)"],
            capture_output=True, text=True, check=False,
        )
        # gcloud --format=value(A,B) outputs fields tab-separated on one line
        parts = r.stdout.strip().split("\t")
        revision_name  = parts[0].strip() if len(parts) > 0 else ""
        actual_image   = parts[1].strip() if len(parts) > 1 else ""
        actual_digest  = actual_image.split("@")[-1] if "@" in actual_image else actual_image
        if actual_digest == expected_dash:
            print(f"  [PASS] dashboard: revision {revision_name} @ {expected_dash[:23]}...")
        else:
            print(f"  [FAIL] dashboard: expected {expected_dash[:23]}...")
            print(f"         got       {actual_digest[:23] if actual_digest else '(none)'} "
                  f"(revision {revision_name})")
            ok = False
    else:
        print("  [SKIP] dashboard image digest not pinned — no check performed")

    # ── One representative job (all jobs share the same image) ─────────────────
    expected_jobs = pulumi_output("jobsImageDigest", stack, cloud)
    if expected_jobs:
        probe_job = "sipp-om-manager"
        r = run(
            ["gcloud", "run", "jobs", "describe", probe_job,
             f"--region={region}", f"--project={project_id}",
             "--format=value(spec.template.spec.template.spec.containers[0].image)"],
            capture_output=True, text=True, check=False,
        )
        actual_image  = r.stdout.strip()
        actual_digest = actual_image.split("@")[-1] if "@" in actual_image else actual_image
        if actual_digest == expected_jobs:
            print(f"  [PASS] jobs ({probe_job}): @ {expected_jobs[:23]}...")
        else:
            print(f"  [FAIL] jobs ({probe_job}): expected {expected_jobs[:23]}...")
            print(f"         got       {actual_digest[:23] if actual_digest else '(none)'}")
            ok = False
    else:
        print("  [SKIP] jobs image digest not pinned — no check performed")

    return ok


def action_up(stack: str, cloud: str, skip_cloud_run: bool = False,
              allow_deletes: bool = False) -> None:
    if cloud == "gcp":
        _ensure_gcp_auth()
    section("PROVISION INFRASTRUCTURE (pulumi up)")
    extra = ["--config", "sipp:skipCloudRun=true"] if skip_cloud_run else []
    if not skip_cloud_run:
        # `pulumi up --config k=v` PERSISTS the value into Pulumi.<stack>.yaml,
        # so phase 1's skipCloudRun=true would silently survive into every
        # later up: the compute layer never provisions, the up reports
        # "unchanged", and the deploy exits green with no dashboard (measured
        # on the first real --action all run, 2026-08-13). Reset explicitly.
        pulumi(["config", "set", "sipp:skipCloudRun", "false"], stack, cloud)
    if not skip_cloud_run and cloud == "gcp":
        _gcp_assert_boot_secrets(pulumi_output("projectId", stack, cloud))
    # Pin the current image digests so a code-only rebuild rolls a new revision.
    # Skipped when Cloud Run isn't being provisioned (first-deploy phase 1).
    if not skip_cloud_run:
        pin_image_digests(stack, cloud)
    if skip_cloud_run:
        _refuse_if_bootstrap_preview_deletes(stack, cloud)
    else:
        # Live-stack up: preview first and refuse ANY deletion/replacement
        # unless --allow-deletes sanctioned it (operator decision 2026-08-16,
        # after the 2026-08-15 incident this guard exists to prevent).
        _refuse_if_preview_deletes(stack, cloud, allow_deletes=allow_deletes)
    pulumi(["up", "--yes"] + extra, stack, cloud)
    print("\n  Infrastructure provisioned.")

    if not skip_cloud_run and cloud == "gcp":
        # Verify the deployed images match what was pinned. If Pulumi's state had
        # already recorded the digest (drift from a prior partial apply), it will
        # skip the update and leave the old image serving — we catch that here and
        # force a refresh+re-up to reconcile actual GCP state before continuing.
        section("VERIFY DEPLOYED IMAGES")
        if not _verify_deployed_images(stack, cloud):
            print("\n  Digest mismatch detected — Pulumi state is drifted from GCP.")
            print("  Running pulumi refresh to sync state, then re-applying...")
            pulumi(["refresh", "--yes"] + extra, stack, cloud)
            pulumi(["up",      "--yes"] + extra, stack, cloud)
            section("RE-VERIFY DEPLOYED IMAGES (post-refresh)")
            if not _verify_deployed_images(stack, cloud):
                print("\n  ERROR: Images still mismatched after refresh + re-up.")
                print("  Manual investigation required — check `gcloud run revisions list`.")
                sys.exit(1)
            print("\n  Image drift corrected successfully.")

    # Re-assert DB grants, then apply any pending migrations. Both are non-fatal:
    # a brand-new instance may not be reachable via the proxy yet, and `verify`
    # will still flag any access gap. On Azure AND AWS grants and migrations are
    # ONE bootstrap job — Azure's runs inside action_all's migrate; AWS's
    # sipp-db-bootstrap task is launched by action_all after this up. Running
    # either action here would execute the bootstrap a second time (measured
    # live 2026-08-14: two run-tasks for one bootstrap).
    if not skip_cloud_run:
        action_grants(stack, cloud, fatal=False)
        if cloud == "gcp":
            action_migrate(stack, cloud, fatal=False)

def action_build(stack: str, cloud: str) -> None:
    if cloud == "gcp":
        _ensure_gcp_auth()
    section("BUILD + PUSH DOCKER IMAGES")
    region = pulumi_output("region", stack, cloud) or ("us-central1" if cloud == "gcp" else "us-east-1")

    if cloud == "gcp":
        project_id = pulumi_output("projectId", stack, cloud)
        if not project_id:
            print("  ERROR: could not read projectId from stack output", file=sys.stderr)
            sys.exit(1)
        registry = f"{region}-docker.pkg.dev/{project_id}/sipp"
        # Use ADC token for docker login — the application-default credentials
        # (service account key or workload identity) have Artifact Registry push
        # permissions in WSL2/CI where the interactive user token may not.
        token_result = run(
            ["gcloud", "auth", "application-default", "print-access-token"],
            capture_output=True, text=True,
        )
        token = token_result.stdout.strip()
        run(
            ["docker", "login", "-u", "oauth2accesstoken", "--password-stdin",
             f"https://{region}-docker.pkg.dev"],
            input=token.encode(),
        )
        # Remove the gcloud credHelper entry so stored token takes precedence.
        docker_cfg_path = Path.home() / ".docker" / "config.json"
        if docker_cfg_path.exists():
            import json as _json
            cfg = _json.loads(docker_cfg_path.read_text())
            cfg.setdefault("credHelpers", {}).pop(f"{region}-docker.pkg.dev", None)
            docker_cfg_path.write_text(_json.dumps(cfg, indent=2))

    elif cloud == "aws":
        # Defect 2 fix: ECR has no push-time auto-create and no path nesting —
        # the old single `sipp-{tenant}` repo made both pushes fail with
        # "repository does not exist". Push each image to its REAL repo URL.
        ecr_dashboard = pulumi_output("ecrRepoDashboard", stack, cloud)
        ecr_jobs = pulumi_output("ecrRepoJobs", stack, cloud)
        if not ecr_dashboard or not ecr_jobs:
            print("  ERROR: could not read ecrRepoDashboard/ecrRepoJobs from stack output",
                  file=sys.stderr)
            sys.exit(1)
        registry = ecr_dashboard.rsplit("/", 1)[0]
        login_pass = run(
            ["aws", "ecr", "get-login-password", f"--region={region}"],
            capture_output=True, text=True,
        ).stdout.strip()
        run(["docker", "login", "--username", "AWS", "--password-stdin", registry],
            input=login_pass.encode())

    elif cloud == "azure":
        acr_name = pulumi_output("acrLoginServer", stack, cloud)
        if not acr_name:
            print("  ERROR: could not read acrLoginServer from stack output", file=sys.stderr)
            sys.exit(1)
        registry = acr_name
        run(["az", "acr", "login", "--name", acr_name.split(".")[0]])

    else:
        print(f"  ERROR: unsupported cloud: {cloud}", file=sys.stderr)
        sys.exit(1)

    # Provenance build args — same derivation and values as local-deploy.sh
    # (short sha, dirty=true/false, UTC stamp), consumed by core/build_info.py
    # for /health .build and runs.code_version. Without these every cloud
    # image reported git_sha=unknown, so the stale-image machinery CLAUDE.md
    # leans on could never compare a cloud container to HEAD.
    sha_r = run(["git", "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, cwd=ROOT, check=False)
    git_sha = (sha_r.stdout or "").strip() or "unknown"
    clean = (run(["git", "diff", "--quiet"], cwd=ROOT, check=False).returncode == 0
             and run(["git", "diff", "--cached", "--quiet"],
                     cwd=ROOT, check=False).returncode == 0)
    git_dirty = "false" if clean else "true"
    build_time = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"  provenance: GIT_SHA={git_sha} GIT_DIRTY={git_dirty} BUILD_TIME={build_time}")

    # The image ships the build context, and config/local/ is baked on purpose
    # (the cloud reads tenant config from it) — so a secret dropped there ships
    # too. Images from 2026-08-14 to 11-12 carried an AWS key CSV, the Plaid
    # client secret and a Pulumi backup. Refuse rather than push one.
    from core.build_context import secret_findings
    leaks = secret_findings(ROOT)
    if leaks:
        for line in leaks:
            print(f"  SECRET IN BUILD CONTEXT: {line}", file=sys.stderr)
        print("  ERROR: refusing to build an image that would carry secrets. "
              "Exclude them in .dockerignore (use **/ — a bare *.x matches the "
              "context root only) or move them out of the repo.", file=sys.stderr)
        sys.exit(1)

    for target, tag in [("dashboard", "dashboard"), ("agents", "jobs")]:
        if cloud == "aws":
            # Push into the repo's real URL (defect 2).
            repo_url = ecr_dashboard if tag == "dashboard" else ecr_jobs
            image = f"{repo_url}:latest"
        else:
            image = f"{registry}/{tag}:latest"
        print(f"\n  Building {target} -> {image}")
        run(["docker", "build", "--target", target, "--platform", "linux/amd64",
             "--build-arg", f"GIT_SHA={git_sha}",
             "--build-arg", f"GIT_DIRTY={git_dirty}",
             "--build-arg", f"BUILD_TIME={build_time}",
             "-t", image, "."], cwd=ROOT)
        run(["docker", "push", image])

    # GCP-only config sync. Azure deleted this step (config is baked into the
    # image; cloud-entrypoint.sh only downloads when GCS_BUCKET is set) and AWS
    # now does the same (defect 7): the old S3 upload printed OK per file and
    # nothing ever read the blobs — a write-only step that broke the first
    # --action all run's honest reporting.
    if cloud == "gcp":
        gcs_bucket = pulumi_output("gcsBucket", stack, cloud)
        if gcs_bucket:
            # config_path(), never ROOT/"config": the tracked copies hold only
            # CHANGE_ME placeholders, so a direct read uploads placeholder
            # tenant identity to GCS and cloud-entrypoint.sh downloads it over
            # /app/config/. It survived only because config/local/ is baked
            # into the image and wins at resolution — i.e. the upload was
            # simultaneously wrong and inert. CLAUDE.md §"Never open a config
            # path directly".
            from core.config_loader import config_path
            for cfg_file in ["office-config.json", "llm.json", "storage.json", "tenant.json"]:
                src = config_path(cfg_file)
                if src.exists():
                    run(["gcloud", "storage", "cp", str(src), f"gs://{gcs_bucket}/config/{cfg_file}"])

    print("\n  Docker images built and pushed.")

# Local credential file -> secret name. ONE module-level constant: GCP and
# Azure must not drift — this exact drift left google-credentials, plaid-tokens
# and sunwest-creds out of the Azure map (without google-credentials no Gmail
# agent can authenticate on Azure).
_SECRET_FILE_MAP = {
    "credentials/credentials.json":             "google-credentials",
    "credentials/token-om.json":                "token-om",
    "credentials/token-ar.json":                "token-ar",
    "credentials/token-ap.json":                "token-ap",
    "credentials/token-invoicing.json":         "token-invoicing",
    "credentials/token-cash.json":              "token-cash",
    "credentials/qbo-creds.json":               "qbo-creds",
    "credentials/encrypted/sunwest-creds.json": "sunwest-creds",
    "credentials/ae-credentials.json":          "ae-credentials",
    "credentials/incorp-creds.json":            "incorp-credentials",
    "credentials/mcp_powertrack_tokens.json":   "mcp-powertrack-tokens",
    "credentials/plaid-tokens.json":            "plaid-tokens",
    # Gmail domain-wide-delegation SA key — required when tenant.json sets
    # gmail_auth="service_account". Absent from this map until 2026-08-16, so
    # the key was never uploaded and the jobs had no delegation credential at
    # all (the five token-* secrets below it are the OAuth-mode shape, which
    # delegation never reads).
    "credentials/sipp-runner-key.json":         "gmail-sa-key",
    # Seeds the cloud copy of the rotated Enphase/Tesla tokens. The agents
    # rewrite this secret themselves on every rotation (F-6); this upload only
    # gives the first cloud execution something current to start from.
    "credentials/monitoring-tokens.json":       "monitoring-tokens",
    # EIA v2 retail-sales API key. Consumers read it via the secret-backed
    # env var (infra/*/__main__.py -> cloud-entrypoint.sh) with a local-dev
    # fallback to the file. test_credential_canonical_paths guards the shape.
    "credentials/eia-api-key.json":             "eia-api-key",
}

# env-sourced integration secrets (PT_TOKEN, Tesla, Enphase) — both clouds.
_ENV_SECRET_MAP = {
    "PT_TOKEN":              "pt-token",
    "TESLA_CLIENT_ID":       "tesla-client-id",
    "TESLA_CLIENT_SECRET":   "tesla-client-secret",
    "TESLA_REFRESH_TOKEN":   "tesla-refresh-token",
    "ENPHASE_API_KEY":       "enphase-api-key",
    "ENPHASE_CLIENT_ID":     "enphase-client-id",
    "ENPHASE_CLIENT_SECRET": "enphase-client-secret",
    "ENPHASE_REFRESH_TOKEN": "enphase-refresh-token",
}

# Value-only secrets the Azure program references (no credential file): sourced
# from env / .env.local the way the integration secrets are.
_AZURE_VALUE_SECRETS = {
    "GEMINI_API_KEY":       "gemini-api-key",
    "DASHBOARD_SECRET_KEY": "dashboard-secret-key",
    "DASHBOARD_API_KEY":    "dashboard-api-key",
    "DB_PASSWORD":          "db-password",
    "DB_POSTGRES_PASSWORD": "db-postgres-password",
    "DB_READONLY_PASSWORD": "db-readonly-password",
    "SUNWEST_MASTER_PWD":   "sunwest-master-pwd",
    "PLAID_CONFIG":         "plaid-config",
}

# AWS and GCP use the SAME value-secret set as Azure (W12 PR 1 unified the
# secret names across all three clouds; W5 gave GCP a real upload path instead
# of a printout of manual commands). One definition, three readers — the
# standing guard in tests/unit/test_deploy_secret_maps.py asserts no drift.
_AWS_VALUE_SECRETS = _AZURE_VALUE_SECRETS
_GCP_VALUE_SECRETS = _AZURE_VALUE_SECRETS


def _read_env_local() -> dict[str, str]:
    """Read key=value pairs from .env.local (lowest-priority env source).

    Through core.env_local, so a literal `$` escaped `$$` for docker-compose
    comes back as `$` — the verbatim read here uploaded the `$$` form of
    TESLA_CLIENT_SECRET to Secret Manager (v11–v13, 2026-10-01) and every Tesla
    token exchange in production answered unauthorized_client.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from core.env_local import read_env_local
    return read_env_local(ROOT / ".env.local")

def action_secrets_azure(stack: str) -> None:
    section("UPLOAD SECRETS TO AZURE KEY VAULT")
    kv_name = pulumi_output("keyVaultName", stack, "azure")
    if not kv_name:
        print("  ERROR: keyVaultName not found in stack output", file=sys.stderr)
        sys.exit(1)

    for local_path, secret_name in _SECRET_FILE_MAP.items():
        src = ROOT / local_path
        if not src.exists():
            print(f"  SKIP {secret_name} — {local_path} not found")
            continue
        # --output none: az prints the created secret INCLUDING ITS VALUE as
        # JSON by default, which put every credential file into the deploy log.
        run(["az", "keyvault", "secret", "set",
             "--vault-name", kv_name,
             "--name", secret_name,
             "--file", str(src),
             "--output", "none"])
        print(f"  OK: {secret_name}")

    # Value-only secrets (no credential file) — sourced from env / .env.local.
    env_local = _read_env_local()
    for env_var, secret_name in _AZURE_VALUE_SECRETS.items():
        val = os.environ.get(env_var) or env_local.get(env_var, "")
        if not val and secret_name == "db-postgres-password":
            # The Flexible Server admin password IS the pulumi config
            # sipp:dbPassword — the two must never drift, or the bootstrap
            # job's DB_ADMIN_PASSWORD (read from this KV secret) cannot
            # authenticate as sipp_admin. Default from the stack config so an
            # operator does not have to keep two copies in sync by hand.
            # NB: `pulumi config get` prints a secret's plaintext with NO
            # flag; --show-secrets belongs to `pulumi config` (list) and is
            # rejected here — which left the placeholder in place while this
            # step printed a skip (measured on the first live run).
            r = run(["pulumi", "config", "get", "sipp:dbPassword",
                     "--stack", stack],
                    cwd=INFRA["azure"], check=False, capture_output=True, text=True)
            val = (r.stdout or "").strip() if r.returncode == 0 else ""
            if val:
                print(f"  {secret_name}: defaulting from pulumi config sipp:dbPassword")
        if not val:
            print(f"  SKIP {secret_name} — {env_var} not set (placeholder remains)")
            continue
        # subprocess directly — run() echoes the command line, which here would
        # print the secret value into the deploy log.
        p = subprocess.run(["az", "keyvault", "secret", "set",
                            "--vault-name", kv_name,
                            "--name", secret_name,
                            "--value", val,
                            "--output", "none"], capture_output=True, text=True)
        if p.returncode != 0:
            print(f"  FAIL {secret_name}: {(p.stderr or '').strip()}", file=sys.stderr)
            sys.exit(p.returncode)
        print(f"  OK: {secret_name} (from {env_var})")

def action_verify_azure(stack: str) -> None:
    section("VERIFY AZURE DEPLOYMENT")
    failed = False
    dashboard_url = pulumi_output("dashboardUrl", stack, "azure")
    print(f"  Dashboard URL: {dashboard_url or 'not deployed yet'}")
    if not dashboard_url:
        # No dashboard at all is a verification FAILURE, not a shrug — this is
        # exactly how the persisted-skipCloudRun bug sailed through: verify
        # printed "not deployed yet" and exited 0.
        failed = True
    if dashboard_url:
        import urllib.request
        try:
            # Container Apps serves HTTPS and redirects HTTP — the program
            # exports a bare FQDN, so probe https:// explicitly.
            with urllib.request.urlopen(f"https://{dashboard_url}/health", timeout=10) as r:
                print(f"  /health -> {r.status}")
                if r.status != 200:
                    failed = True
        except Exception as e:
            print(f"  /health check failed: {e}")
            failed = True

    # Enumerate jobs the way the GCP verify does.
    rg = pulumi_output("resourceGroup", stack, "azure")
    if rg:
        r = run(["az", "containerapp", "job", "list", "--resource-group", rg],
                check=False, capture_output=True, text=True)
        try:
            jobs = json.loads(r.stdout or "[]")
            for j in sorted(jobs, key=lambda x: x.get("name", "")):
                state = (j.get("properties") or {}).get("provisioningState") \
                    or j.get("provisioningState", "?")
                print(f"  Job {j.get('name')}: {state}")
        except Exception:
            print(f"  az containerapp job list failed: {(r.stderr or r.stdout or '').strip()}")
    else:
        print("  resourceGroup output not found — skipping job enumeration")

    if failed:
        # A verify that prints a failure and exits 0 reads as green in CI.
        print("  VERIFY FAILED — no dashboard deployed or /health not answering 200.",
              file=sys.stderr)
        sys.exit(1)

def action_verify_aws(stack: str) -> None:
    section("VERIFY AWS DEPLOYMENT")
    failed = False
    region = pulumi_output("region", stack, "aws") or "us-east-1"
    dashboard_url = pulumi_output("dashboardUrl", stack, "aws")
    print(f"  Dashboard URL: {dashboard_url or 'not deployed yet'}")
    if not dashboard_url:
        # No dashboard at all is a verification FAILURE, not a shrug — this is
        # exactly how the persisted-skipCloudRun bug sailed through: verify
        # printed "not deployed yet" and exited 0.
        failed = True
    if dashboard_url:
        import time as _time
        import urllib.request
        # A freshly-created ECS service takes minutes to register with the
        # target group and pass the /health check (interval 30s, healthy
        # threshold 3). Verify polls for up to ~4 minutes before failing —
        # otherwise `--action all` on a fresh stack always fails verify.
        health_ok = False
        deadline = _time.monotonic() + 240
        while _time.monotonic() < deadline:
            try:
                # ALB listener is HTTP:80 (ACM/HTTPS is an owner decision). The
                # health check must answer 200 or the target group keeps draining.
                with urllib.request.urlopen(f"http://{dashboard_url}/health", timeout=10) as r:
                    print(f"  /health -> {r.status}")
                    if r.status == 200:
                        health_ok = True
                        failed = False
                        break
                    failed = True
            except Exception as e:
                print(f"  /health check failed: {e}")
                failed = True
            if _time.monotonic() >= deadline:
                break
            _time.sleep(15)
        if not health_ok:
            print("  /health never returned 200 within the wait window.", file=sys.stderr)

    # Enumerate EventBridge schedules the way the GCP verify enumerates jobs.
    group = pulumi_output("schedulerGroupName", stack, "aws")
    if group:
        r = run(["aws", "scheduler", "list-schedules", "--group-name", group,
                 "--region", region, "--query", "Schedules[].Name",
                 "--output", "json"],
                check=False, capture_output=True, text=True)
        try:
            names = json.loads(r.stdout or "[]")
            print(f"  EventBridge schedules: {len(names)}")
            for name in sorted(names):
                print(f"    {name}")
        except Exception:
            print(f"  aws scheduler list-schedules failed: {(r.stderr or r.stdout or '').strip()}")
    else:
        print("  schedulerGroupName output not found — skipping schedule enumeration")

    # Dashboard service state.
    cluster = pulumi_output("ecsClusterArn", stack, "aws")
    service = pulumi_output("ecsDashboardServiceName", stack, "aws")
    if cluster and service:
        r = run(["aws", "ecs", "describe-services", "--cluster", cluster,
                 "--services", service, "--region", region,
                 "--query", "services[0].{running:runningCount,desired:desiredCount}",
                 "--output", "json"],
                check=False, capture_output=True, text=True)
        try:
            state = json.loads(r.stdout or "{}")
            running = state.get("running", 0)
            print(f"  Dashboard service: running {running} (desired {state.get('desired', '?')})")
            if int(running or 0) < 1:
                failed = True
        except Exception:
            print(f"  aws ecs describe-services failed: {(r.stderr or r.stdout or '').strip()}")

    if failed:
        # A verify that prints a failure and exits 0 reads as green in CI.
        print("  VERIFY FAILED — no dashboard deployed or /health not answering 200.",
              file=sys.stderr)
        sys.exit(1)


def action_secrets(stack: str, cloud: str) -> None:
    if cloud == "azure":
        action_secrets_azure(stack)
        return
    if cloud == "gcp":
        _ensure_gcp_auth()
    section("UPLOAD SECRETS")
    project_id = pulumi_output("projectId", stack, cloud)
    region     = pulumi_output("region", stack, cloud) or "us-east-1"

    # local file path → secret name (single module-level constant)
    secret_map = _SECRET_FILE_MAP

    # env-sourced integration secrets (PT_TOKEN, Tesla, Enphase): read from the
    # environment or .env.local; SKIP when absent — placeholder versions from
    # Pulumi keep the jobs bootable and the adapters gracefully skip.
    env_secret_map = _ENV_SECRET_MAP
    env_local = _read_env_local()
    for env_var, secret_name in env_secret_map.items():
        val = os.environ.get(env_var) or env_local.get(env_var, "")
        if not val:
            print(f"  SKIP {secret_name} — {env_var} not set (graceful-skip placeholder remains)")
            continue
        p = _gcloud_run(
            ["gcloud", "secrets", "versions", "add", secret_name,
             f"--project={project_id}", "--data-file=-"],
            input=val.encode(), capture_output=True)
        print(f"  {'OK  ' if p.returncode == 0 else 'FAIL'} {secret_name} (from {env_var})")

    for local_rel, secret_name in secret_map.items():
        local_path = ROOT / local_rel
        if not local_path.exists():
            print(f"  WARN: {local_rel} not found — skipping {secret_name}")
            continue

        if cloud == "gcp":
            verified, latest_secs = _gcp_latest_secret_version_epoch(
                project_id, secret_name)
            if not verified:
                # FAIL CLOSED. An unreadable lookup used to mean "upload
                # anyway", which is how a stale local file replaced a live
                # rotated token.
                print(
                    f"  SKIP {secret_name} — could not read Secret Manager's "
                    f"newest version, so it is not safe to upload over it. "
                    f"Check gcloud auth/permissions and re-run --action secrets."
                )
                continue
            if latest_secs is not None and latest_secs > local_path.stat().st_mtime:
                print(
                    f"  SKIP {secret_name} — Secret Manager's newest version is NEWER "
                    f"than your local {local_rel} (a cloud job rotated it but never "
                    f"synced back). Uploading would clobber a live token with a stale "
                    f"copy. Sync {local_rel} down or re-auth, then re-run --action "
                    f"secrets."
                )
                continue

        data = local_path.read_bytes()
        if cloud == "gcp":
            r = run(["gcloud", "secrets", "versions", "add", secret_name,
                     "--data-file=-", f"--project={project_id}"],
                    input=data, capture_output=True, check=False)
            if r.returncode != 0:
                r2 = run(["gcloud", "secrets", "create", secret_name,
                          "--data-file=-", f"--project={project_id}"],
                         input=data, capture_output=True, check=False)
                if r2.returncode != 0:
                    print(f"  FAIL: {secret_name}")
                    print(r2.stderr.strip() or r.stderr.strip(), file=sys.stderr)
                    continue
        elif cloud == "aws":
            _aws_put_secret(secret_name, data.decode(), region)
        print(f"  OK: {secret_name}")

    # Value-only secrets for AWS (no credential file) — the same set Azure
    # uses (W12 PR 1: one secret-name set across all clouds). db-postgres-
    # password defaults from the pulumi config so the operator does not keep
    # two copies of the admin password in sync (same rule as Azure).
    if cloud == "aws":
        env_local = _read_env_local()
        for env_var, secret_name in _AWS_VALUE_SECRETS.items():
            val = os.environ.get(env_var) or env_local.get(env_var, "")
            if not val and secret_name == "db-postgres-password":
                r = run(["pulumi", "config", "get", "sipp:dbPassword",
                         "--stack", stack],
                        cwd=INFRA["aws"], check=False, capture_output=True, text=True)
                val = (r.stdout or "").strip() if r.returncode == 0 else ""
                if val:
                    print(f"  {secret_name}: defaulting from pulumi config sipp:dbPassword")
            if not val:
                print(f"  SKIP {secret_name} — {env_var} not set (placeholder remains)")
                continue
            _aws_put_secret(secret_name, val, region)
            print(f"  OK: {secret_name} (from {env_var})")

    # Value-only secrets for GCP — the same set the other two clouds upload
    # (one secret-name set across all clouds). Previously these were only
    # PRINTED as manual commands here, so a fresh GCP deploy shipped with
    # whatever the secrets happened to hold. db-password defaults from the
    # pulumi config: sipp:dbPassword IS sipp_app's password (Pulumi sets the
    # SQL user from it), and the two must never drift. db-postgres-password
    # gets no such default — on GCP the postgres superuser's password is set
    # separately (gcloud sql users set-password), not derived from the app's.
    if cloud == "gcp":
        for env_var, secret_name in _GCP_VALUE_SECRETS.items():
            val = os.environ.get(env_var) or env_local.get(env_var, "")
            if not val and secret_name == "db-password":
                r = run(["pulumi", "config", "get", "sipp:dbPassword",
                         "--stack", stack],
                        cwd=INFRA["gcp"], check=False, capture_output=True, text=True)
                val = (r.stdout or "").strip() if r.returncode == 0 else ""
                if val:
                    print(f"  {secret_name}: defaulting from pulumi config sipp:dbPassword")
            if not val:
                print(f"  SKIP {secret_name} — {env_var} not set (existing version, if any, remains)")
                continue
            # subprocess directly — run() echoes the command line; the value
            # goes via stdin so it never reaches the deploy log either way.
            p = _gcloud_run(
                ["gcloud", "secrets", "versions", "add", secret_name,
                 f"--project={project_id}", "--data-file=-"],
                input=val.encode(), capture_output=True)
            if p.returncode != 0:
                print(f"  FAIL {secret_name}: {p.stderr.decode('utf-8', 'replace').strip()}",
                      file=sys.stderr)
                sys.exit(p.returncode)
            print(f"  OK: {secret_name} (from {env_var})")

        # Pulumi no longer seeds placeholder versions (they overwrote the real
        # DB passwords on 2026-06-12), but Cloud Run refuses to create a
        # revision/job whose secret-ref resolves to a secret with NO version.
        # Backstop: give every version-less secret a WHITESPACE-ONLY version —
        # Secret Manager rejects a truly empty payload ("Secret Payload cannot
        # be empty", measured 2026-08-14; the first version of this loop
        # ignored that error and printed "seeded" 13 times while seeding
        # nothing, and the full up then failed on every job's secret ref).
        # Consumers strip; _real_secret() treats whitespace as absent. Seeded
        # only where NO version exists, so a real value can never be clobbered.
        section("ENSURE EVERY SECRET HAS A VERSION")
        r = run(["gcloud", "secrets", "list", f"--project={project_id}",
                 "--format=value(name)"], capture_output=True, text=True, check=False)
        for sname in sorted(filter(None, (r.stdout or "").split())):
            v = run(["gcloud", "secrets", "versions", "list", sname,
                     f"--project={project_id}", "--limit=1", "--format=value(name)"],
                    capture_output=True, text=True, check=False)
            if not (v.stdout or "").strip():
                p = _gcloud_run(
                    ["gcloud", "secrets", "versions", "add", sname,
                     f"--project={project_id}", "--data-file=-"],
                    input=b"\n", capture_output=True)
                if p.returncode != 0:
                    print(f"  FAIL {sname}: could not seed a version — "
                          f"{p.stderr.decode('utf-8', 'replace').strip()}",
                          file=sys.stderr)
                    sys.exit(p.returncode)
                print(f"  {sname}: seeded blank version (was version-less)")

def action_reauth(stack: str, cloud: str) -> None:
    """Refresh the active cloud's credentials.

    GCP: verify + refresh both gcloud tokens. Azure: `az login` is the
    operator's job — there is no equivalent non-interactive flow here.
    AWS: verify `aws sts get-caller-identity`; the operator re-authenticates
    with `aws configure sso` / env vars when it fails.
    """
    if cloud == "gcp":
        _ensure_gcp_auth(allow_deployer_key=False)
        return
    if cloud == "aws":
        section("VERIFY AWS CREDENTIALS")
        r = run(["aws", "sts", "get-caller-identity"],
                check=False, capture_output=True, text=True)
        if r.returncode == 0:
            try:
                ident = json.loads(r.stdout)
                print(f"  Authenticated as: {ident.get('Arn', '?')}")
                return
            except Exception:
                pass
            print(f"  aws sts get-caller-identity OK:\n  {r.stdout.strip()}")
            return
        print("  ERROR: AWS credentials are not valid or not configured.\n"
              "  Re-authenticate with `aws configure sso`, `aws configure`, or by\n"
              "  exporting AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY/AWS_SESSION_TOKEN,\n"
              "  then re-run this action.", file=sys.stderr)
        sys.exit(1)
    unsupported("reauth", cloud, "gcp, aws")


def _aws_put_secret(name: str, value: str, region: str) -> None:
    import importlib
    boto3 = importlib.import_module("boto3")
    sm = boto3.client("secretsmanager", region_name=region)
    try:
        sm.put_secret_value(SecretId=name, SecretString=value)
    except Exception:
        try:
            sm.create_secret(Name=name, SecretString=value)
        except Exception as e:
            print(f"    WARN: {name}: {e}")

def action_verify(stack: str, cloud: str) -> None:
    if cloud == "azure":
        action_verify_azure(stack)
        return
    if cloud == "aws":
        action_verify_aws(stack)
        return
    if cloud != "gcp":
        unsupported("verify", cloud, "gcp, azure, aws")
        return
    _ensure_gcp_auth()
    section("VERIFY DEPLOYMENT")
    project_id = pulumi_output("projectId", stack, cloud)
    region     = pulumi_output("region", stack, cloud) or "us-central1"
    failed = False

    if cloud == "gcp":
        # Cloud SQL
        r = run(["gcloud", "sql", "instances", "describe", "sipp-db",
                 f"--project={project_id}", "--format=value(state)"],
                capture_output=True, text=True, check=False)
        state = r.stdout.strip()
        print(f"  Cloud SQL: {state}" if state else "  Cloud SQL: NOT FOUND")
        if state != "RUNNABLE":
            failed = True

        # Dashboard
        r = run(["gcloud", "run", "services", "describe", "sipp-dashboard",
                 f"--region={region}", f"--project={project_id}", "--format=value(status.url)"],
                capture_output=True, text=True, check=False)
        url = r.stdout.strip()
        print(f"  Dashboard: {url}" if url else "  Dashboard: NOT DEPLOYED")
        if not url:
            # No dashboard at all is a verification FAILURE, not a shrug — the
            # persisted-skipCloudRun bug sailed through exactly here: verify
            # printed "NOT DEPLOYED" and exited 0 (same lesson as AWS/Azure).
            failed = True

        # Jobs — the config-derived set (gcp_joblist), not a hand-picked sample.
        sys.path.insert(0, str(INFRA["gcp"]))
        import gcp_joblist  # noqa: E402
        job_names = sorted(
            {j["name"] for j in gcp_joblist.cloud_jobs(gcp_joblist.load_agents())}
            | {s[0] for s in gcp_joblist.SCRIPT_JOBS})
        for job in job_names:
            r = run(["gcloud", "run", "jobs", "describe", job,
                     f"--region={region}", f"--project={project_id}", "--format=value(metadata.name)"],
                    capture_output=True, text=True, check=False)
            ok = bool(r.stdout.strip())
            print(f"  Job {job}: {'OK' if ok else 'NOT DEPLOYED'}")
            if not ok:
                failed = True

        # Image digest check — confirms pulumi up actually rolled the expected image.
        section("VERIFY DEPLOYED IMAGES")
        if not _verify_deployed_images(stack, cloud):
            failed = True

        # /health through the public LB + IAP — the only path that proves what
        # a browser reaches (the run.app URL is internal-ingress and unreachable).
        section("VERIFY /health VIA IAP")
        if not _gcp_iap_health_probe(stack, cloud, project_id):
            failed = True

        # DB access check — the app user must be able to read every table.
        print("\n  DB access (sipp_app can read all tables):")
        if _ensure_proxy():
            # Same host/port pin as action_grants — inherited DB_HOST/DB_PORT
            # from .env.local point at the local compose stack, not the proxy.
            env = dict(os.environ, PROJECT_ID=project_id or "",
                       DB_HOST="127.0.0.1", DB_PORT=_proxy_port())
            r = run([sys.executable, str(ROOT / "scripts" / "grant_db_access.py"),
                     "--verify-only"], env=env, check=False)
            if r.returncode != 0:
                failed = True
            # Also verify the read-only role for the MCP DB server
            print("\n  Read-only role (sipp_readonly):")
            r = run([sys.executable, str(ROOT / "scripts" / "create_readonly_role.py"),
                     "--verify"], env=env, check=False)
            if r.returncode != 0:
                failed = True
        else:
            print("    FAILED — Cloud SQL proxy unavailable")
            failed = True

    if failed:
        # A verify that prints a failure and exits 0 reads as green in CI.
        print("\n  VERIFY FAILED — see the failing checks above.", file=sys.stderr)
        sys.exit(1)

def action_status(stack: str, cloud: str) -> None:
    if cloud == "gcp":
        _ensure_gcp_auth()
    section("SERVICE STATUS")
    project_id = pulumi_output("projectId", stack, cloud)
    region     = pulumi_output("region", stack, cloud) or "us-central1"
    gcs_bucket = pulumi_output("gcsBucket", stack, cloud)

    print(f"\n  Stack:      {stack}")
    print(f"  Cloud:      {cloud}")
    if cloud == "gcp":
        print(f"  Project:    {project_id}")
        print(f"  Region:     {region}")
        print(f"  GCS Bucket: {gcs_bucket}")
        print()
        print("  Monthly cost estimate (GCP):")
        print("    Cloud SQL db-f1-micro:   ~$7/month")
        print("    Cloud Run (dashboard):   ~$0 (scale-to-zero)")
        print("    Cloud Run Jobs (8):      ~$1/month")
        print("    Cloud Scheduler (10):    ~$0.40/month")
        print("    Total:                   ~$8-13/month")
    elif cloud == "azure":
        print(f"  Key Vault:  {pulumi_output('keyVaultName', stack, cloud)}")
        print(f"  ACR:        {pulumi_output('acrLoginServer', stack, cloud)}")
        print(f"  Postgres:   {pulumi_output('postgresHost', stack, cloud)}")
        print(f"  Dashboard:  {pulumi_output('dashboardUrl', stack, cloud)}")
    elif cloud == "aws":
        print(f"  ECR:        {pulumi_output('ecrRepoDashboard', stack, cloud)}")
        print(f"  RDS:        {pulumi_output('rdsEndpoint', stack, cloud)}")
        print(f"  S3:         {pulumi_output('s3Bucket', stack, cloud)}")
        print(f"  Dashboard:  {pulumi_output('dashboardUrl', stack, cloud)}")
        print(f"  Cluster:    {pulumi_output('ecsClusterArn', stack, cloud)}")
    else:
        print(f"  Project:    {project_id}")
        print(f"  Region:     {region}")

def run_capture(cmd: list[str]) -> str:
    """Run a command and return stripped stdout (empty string on failure)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return r.stdout.strip()
    except subprocess.CalledProcessError:
        return ""

def action_halt(stack: str, cloud: str) -> None:
    """Pause every Cloud Scheduler job and block dashboard ingress.

    Cloud Run rejects --max-instances=0 (the old implementation never worked);
    --ingress=internal blocks the IAP load balancer so scale-to-zero idles the
    service to 0 instances. Cloud SQL is left untouched. Fully reversible via
    action_resume.
    """
    section("HALT — pause scheduler jobs + block dashboard ingress")
    if cloud == "azure":
        # jobsPaused makes the program emit never-firing crons (Container Apps
        # schedule triggers have no paused state) + pulumi up + ingress off.
        pulumi(["config", "set", "sipp:jobsPaused", "true"], stack, cloud)
        pulumi(["up", "--yes"], stack, cloud)
        print("  Azure: schedule jobs paused (never-firing crons).")
        rg = pulumi_output("resourceGroup", stack, cloud)
        if not rg:
            print("  WARNING: resourceGroup output not found — dashboard ingress NOT disabled.",
                  file=sys.stderr)
            return
        r = run(["az", "containerapp", "ingress", "disable",
                 "--name", "sipp-dashboard", "--resource-group", rg], check=False)
        if r.returncode == 0:
            print("  Dashboard ingress disabled.")
        else:
            print("  WARNING: dashboard ingress disable failed — dashboard is still reachable.",
                  file=sys.stderr)
        return
    if cloud == "aws":
        # jobsPaused sets every schedule state to DISABLED (EventBridge has no paused
        # state; never-firing crons are REJECTED by the scheduler — live finding
        # 2026-08-14) + pulumi up, then scale the dashboard service to 0.
        pulumi(["config", "set", "sipp:jobsPaused", "true"], stack, cloud)
        pulumi(["up", "--yes"], stack, cloud)
        print("  AWS: schedule jobs paused (state=DISABLED).")
        cluster = pulumi_output("ecsClusterArn", stack, cloud)
        service = pulumi_output("ecsDashboardServiceName", stack, cloud)
        region = pulumi_output("region", stack, cloud) or "us-east-1"
        if not cluster or not service:
            print("  WARNING: ecsClusterArn/ecsDashboardServiceName outputs not found — "
                  "dashboard service NOT scaled to 0.", file=sys.stderr)
            return
        r = run(["aws", "ecs", "update-service", "--cluster", cluster,
                 "--service", service, "--desired-count", "0", "--region", region],
                check=False)
        if r.returncode == 0:
            print("  Dashboard service scaled to 0.")
        else:
            print("  WARNING: dashboard service scale-to-0 failed — dashboard is still running.",
                  file=sys.stderr)
        return
    if cloud != "gcp":
        unsupported("halt", cloud, "gcp, azure, aws")
        return
    # Persist the paused state into the stack config FIRST: the imperative
    # gcloud pauses below live outside Pulumi's state, so without this any
    # later `pulumi up` would recreate/reconcile every scheduler job UNPAUSED
    # — silently resuming a halted deployment.
    pulumi(["config", "set", "sipp:jobsPaused", "true"], stack, cloud)
    project_id = pulumi_output("projectId", stack, cloud)
    region     = pulumi_output("region", stack, cloud) or "us-central1"
    jobs = run_capture(["gcloud", "scheduler", "jobs", "list",
                        f"--project={project_id}", f"--location={region}",
                        "--format=value(name.basename())"]).split()
    for j in jobs:
        run(["gcloud", "scheduler", "jobs", "pause", j,
             f"--project={project_id}", f"--location={region}", "--quiet"])
    print(f"  Paused {len(jobs)} scheduler jobs (sipp:jobsPaused=true persisted).")
    run(["gcloud", "run", "services", "update", "sipp-dashboard",
         f"--region={region}", "--ingress=internal", f"--project={project_id}"])
    print("  Dashboard ingress blocked (internal). Cloud SQL still running.")

def action_resume(stack: str, cloud: str) -> None:
    section("RESUME — resume scheduler jobs + restore dashboard ingress")
    if cloud == "azure":
        pulumi(["config", "set", "sipp:jobsPaused", "false"], stack, cloud)
        pulumi(["up", "--yes"], stack, cloud)
        print("  Azure: schedule jobs resumed (real crons restored).")
        rg = pulumi_output("resourceGroup", stack, cloud)
        if not rg:
            print("  WARNING: resourceGroup output not found — dashboard ingress NOT re-enabled.",
                  file=sys.stderr)
            return
        r = run(["az", "containerapp", "ingress", "enable",
                 "--name", "sipp-dashboard", "--resource-group", rg,
                 "--type", "external", "--target-port", "5050"], check=False)
        if r.returncode == 0:
            print("  Dashboard ingress enabled.")
        else:
            print("  WARNING: dashboard ingress enable failed — dashboard is still unreachable.",
                  file=sys.stderr)
        return
    if cloud == "aws":
        # Schedules re-enabled (state=ENABLED) + dashboard service scaled back to 1.
        pulumi(["config", "set", "sipp:jobsPaused", "false"], stack, cloud)
        pulumi(["up", "--yes"], stack, cloud)
        print("  AWS: schedule jobs resumed (state=ENABLED).")
        cluster = pulumi_output("ecsClusterArn", stack, cloud)
        service = pulumi_output("ecsDashboardServiceName", stack, cloud)
        region = pulumi_output("region", stack, cloud) or "us-east-1"
        if not cluster or not service:
            print("  WARNING: ecsClusterArn/ecsDashboardServiceName outputs not found — "
                  "dashboard service NOT restored.", file=sys.stderr)
            return
        r = run(["aws", "ecs", "update-service", "--cluster", cluster,
                 "--service", service, "--desired-count", "1", "--region", region],
                check=False)
        if r.returncode == 0:
            print("  Dashboard service scaled to 1.")
        else:
            print("  WARNING: dashboard service scale-to-1 failed — dashboard is still down.",
                  file=sys.stderr)
        return
    if cloud != "gcp":
        unsupported("resume", cloud, "gcp, azure, aws")
        return
    # Mirror of halt: keep the stack config agreeing with the imperative state.
    pulumi(["config", "set", "sipp:jobsPaused", "false"], stack, cloud)
    project_id = pulumi_output("projectId", stack, cloud)
    region     = pulumi_output("region", stack, cloud) or "us-central1"
    jobs = run_capture(["gcloud", "scheduler", "jobs", "list",
                        f"--project={project_id}", f"--location={region}",
                        "--format=value(name.basename())"]).split()
    for j in jobs:
        run(["gcloud", "scheduler", "jobs", "resume", j,
             f"--project={project_id}", f"--location={region}", "--quiet"])
    print(f"  Resumed {len(jobs)} scheduler jobs (sipp:jobsPaused=false persisted).")
    run(["gcloud", "run", "services", "update", "sipp-dashboard",
         f"--region={region}", "--ingress=internal-and-cloud-load-balancing",
         f"--project={project_id}"])
    print("  Dashboard ingress restored (internal-and-cloud-load-balancing).")

def action_refresh(stack: str, cloud: str) -> None:
    """One-button credential refresh.

    After you re-auth locally (new credentials/token-*.json, ae-credentials.json,
    mcp_powertrack_tokens.json, etc.), this uploads them as new Secret Manager
    versions and rolls the dashboard so it picks them up immediately. Cloud Run
    JOBS resolve version=latest at the start of each execution, so they pick up
    the refreshed values automatically on their next scheduled run — only the
    long-running dashboard service needs a roll.

    Note: Pulumi never manages secret VALUES (only the secret containers + the
    version=latest wiring), so this is fully decoupled from `pulumi up` and never
    conflicts with it.
    """
    import time as _time
    # 1. Upload refreshed local credential files as new secret versions
    action_secrets(stack, cloud)

    # 2. Force the dashboard to a fresh revision so version=latest re-resolves
    section("ROLL DASHBOARD (pick up refreshed secrets)")
    if cloud == "gcp":
        project_id = pulumi_output("projectId", stack, cloud)
        region     = pulumi_output("region", stack, cloud) or "us-central1"
        # A throwaway timestamp env var is the standard way to force a Cloud Run
        # revision. It causes a harmless, self-correcting diff vs the Pulumi
        # program (a later `pulumi up` simply rolls one more revision) — secret
        # values are unaffected either way.
        run(["gcloud", "run", "services", "update", "sipp-dashboard",
             f"--region={region}", f"--project={project_id}",
             f"--update-env-vars=CREDS_REFRESHED_AT={int(_time.time())}"])
        print("  Dashboard rolled — new instances use the refreshed secrets.")
        print("  Jobs pick up refreshed secrets automatically on their next run.")
    elif cloud == "azure":
        # Container Apps resolves Key Vault references at revision creation,
        # so a KV update is invisible to the running dashboard until a new
        # revision rolls. Same throwaway-env-var trick as GCP; the diff vs the
        # pulumi program is harmless and self-correcting on the next `up`.
        rg = pulumi_output("resourceGroup", stack, "azure")
        if not rg:
            print("  WARNING: resourceGroup output not found — dashboard NOT rolled;"
                  " it keeps serving the old secret values.", file=sys.stderr)
            return
        run(["az", "containerapp", "update", "--name", "sipp-dashboard",
             "--resource-group", rg,
             "--set-env-vars", f"CREDS_REFRESHED_AT={int(_time.time())}"])
        print("  Dashboard rolled — the new revision re-resolves Key Vault references.")
        print("  Jobs re-resolve KV references at each execution start.")
    elif cloud == "aws":
        # ECS reads Secrets Manager values at task START; a force-new-deployment
        # replaces the running dashboard tasks so they re-read the current
        # secret versions. Jobs already re-read on each scheduled RunTask.
        cluster = pulumi_output("ecsClusterArn", stack, "aws")
        service = pulumi_output("ecsDashboardServiceName", stack, "aws")
        region = pulumi_output("region", stack, "aws") or "us-east-1"
        if not cluster or not service:
            print("  WARNING: ecsClusterArn/ecsDashboardServiceName outputs not found — "
                  "dashboard NOT rolled; it keeps serving the old secret values.",
                  file=sys.stderr)
            return
        run(["aws", "ecs", "update-service", "--cluster", cluster,
             "--service", service, "--force-new-deployment", "--region", region])
        print("  Dashboard forced to a new deployment — new tasks re-read Secrets Manager.")
        print("  Jobs pick up refreshed secrets on their next scheduled run.")
    else:
        print(f"  Secrets uploaded. Roll the {cloud} dashboard service to pick up"
              f" the new versions (compute-specific).")

def action_undeploy(stack: str, cloud: str) -> None:
    """Surgical undeploy: delete Cloud Run service, Cloud Run jobs, and Cloud Scheduler
    jobs for this stack.  Cloud SQL, Secret Manager secrets, GCS bucket, and the
    Pulumi state are all left intact so a subsequent `pulumi up` can redeploy cleanly.

    Use `destroy` for a full teardown including the database.
    """
    section("UNDEPLOY — Remove Cloud Run + Scheduler (data preserved)")
    project_id = pulumi_output("projectId", stack, cloud)
    region     = pulumi_output("region", stack, cloud) or "us-central1"

    if cloud == "gcp":
        # ── Cloud Scheduler jobs ───────────────────────────────────────────────
        print("\n  Listing Cloud Scheduler jobs...")
        r = run(["gcloud", "scheduler", "jobs", "list",
                 f"--location={region}", f"--project={project_id}",
                 "--format=value(name)"],
                capture_output=True, text=True, check=False)
        sched_jobs = [
            line.split("/")[-1] for line in r.stdout.splitlines()
            if "sipp-" in line
        ]
        for sname in sched_jobs:
            print(f"  Deleting scheduler job: {sname}")
            run(["gcloud", "scheduler", "jobs", "delete", sname,
                 f"--location={region}", f"--project={project_id}", "--quiet"],
                check=False)

        # ── Cloud Run jobs ─────────────────────────────────────────────────────
        print("\n  Listing Cloud Run jobs...")
        r = run(["gcloud", "run", "jobs", "list",
                 f"--region={region}", f"--project={project_id}",
                 "--format=value(metadata.name)"],
                capture_output=True, text=True, check=False)
        run_jobs = [j.strip() for j in r.stdout.splitlines() if j.strip().startswith("sipp-")]
        for jname in run_jobs:
            print(f"  Deleting Cloud Run job: {jname}")
            run(["gcloud", "run", "jobs", "delete", jname,
                 f"--region={region}", f"--project={project_id}", "--quiet"],
                check=False)

        # ── Cloud Run service ──────────────────────────────────────────────────
        print("\n  Deleting Cloud Run service: sipp-dashboard")
        run(["gcloud", "run", "services", "delete", "sipp-dashboard",
             f"--region={region}", f"--project={project_id}", "--quiet"],
            check=False)

        print(f"""
  Undeploy complete.
  Cloud SQL, secrets, and GCS bucket are preserved.
  To redeploy: python deploy.py --stack {stack} --cloud gcp --action all
""")

    elif cloud == "aws":
        # For AWS the cleanest surgical path is still pulumi destroy — ECS/Lambda
        # resources are tightly coupled to IAM roles created by Pulumi.
        print("  AWS undeploy delegates to pulumi destroy (ECS/Lambda + IAM are coupled).")
        confirm = input("  Type the stack name to confirm destroy: ").strip()
        if confirm != stack:
            print("  Aborted.")
            sys.exit(1)
        pulumi(["destroy", "--yes"], stack, cloud)

    else:
        print(f"  undeploy not implemented for cloud={cloud}")
        sys.exit(1)


def action_destroy(stack: str, cloud: str) -> None:
    """Full teardown via pulumi destroy. Deletes EVERYTHING including Cloud SQL
    (all data lost), Secret Manager secrets, GCS bucket, VPC, and service accounts.

    This is irreversible. Requires typing the stack name to confirm.
    """
    section("DESTROY — Full pulumi teardown (IRREVERSIBLE)")
    print(f"""
  WARNING: This will permanently delete all infrastructure for stack '{stack}',
  including the Cloud SQL database (ALL DATA LOST), Secret Manager secrets,
  GCS bucket, and all Cloud Run resources.

  This cannot be undone.
""")
    confirm = input(f"  Type the stack name '{stack}' to confirm: ").strip()
    if confirm != stack:
        print("  Aborted.")
        sys.exit(1)
    pulumi(["destroy", "--yes"], stack, cloud)
    print(f"\n  Stack '{stack}' fully destroyed.")


def action_all(stack: str, cloud: str) -> None:
    """Full deployment: provision infra, build images, upload secrets, verify.

    Safe against both a brand-new stack and a redeploy of an existing one.
    """
    # Phase 1: provision base infra without the compute layer (images don't
    # exist yet — Container Apps / Cloud Run validate the image at create).
    # Only meaningful — and only safe — against a genuinely empty stack:
    # skipCloudRun=true makes Pulumi's diff read "desired state has zero
    # compute resources", which DELETES them if the stack already has them.
    # Measured 2026-08-15: running this against the already-live `acme` stack
    # deleted the load balancer, IAP bindings, and all 22 Cloud Scheduler
    # triggers before deletion_protection stopped it from taking the Cloud
    # Run Service/Jobs too. An existing stack's compute layer is provisioned
    # by Phase 4 alone, same as any other change to it.
    if _stack_has_resources(stack, cloud):
        print("\n  Existing stack detected — skipping the skip-cloud-run "
              "bootstrap phase (Phase 4 provisions everything in one pass).")
    else:
        action_up(stack, cloud, skip_cloud_run=True)
    # Phase 2: build + push images
    action_build(stack, cloud)
    # Phase 3: upload secrets BEFORE the compute layer exists. Container Apps
    # resolves Key Vault references at revision creation, so uploading after
    # phase 4 would leave the first dashboard revision serving placeholder
    # secrets until something rolls a new revision.
    action_secrets(stack, cloud)
    # Phase 4: provision the compute layer now that images + secrets exist.
    # action_up's tail also re-asserts grants and (non-Azure) migrations —
    # on Azure that is the sipp-db-bootstrap job, run exactly once.
    action_up(stack, cloud, skip_cloud_run=False)
    # Phase 5: ensure the app DB user can read every table (restore-safe).
    # Azure already ran the bootstrap job inside phase 4's action_up.
    if cloud != "azure":
        action_grants(stack, cloud, fatal=False)
        # Phase 5.5: apply pending schema migrations
        action_migrate(stack, cloud, fatal=False)
    # Phase 6: verify
    action_verify(stack, cloud)

# ── CLI entry point ───────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="SIPP deployment CLI")
    parser.add_argument("--stack",  required=True, help="Pulumi stack name (e.g. your-tenant)")
    parser.add_argument("--cloud",  default="gcp", choices=["gcp", "aws", "azure"], help="Cloud provider")
    parser.add_argument("--action", required=True,
                        choices=["up", "build", "secrets", "refresh", "verify",
                                 "grants", "migrate", "status", "halt", "resume", "all",
                                 "undeploy", "destroy", "reauth"],
                        help="Action to perform")
    parser.add_argument("--allow-deletes", action="store_true",
                        help="Sanction destructive operations in `--action up`. "
                             "Without this, an up whose preview contains any "
                             "delete/replace is refused (the 2026-08-15 incident "
                             "guard). The destructive plan is printed either way.")
    args = parser.parse_args()

    infra_dir = INFRA.get(args.cloud)
    if not infra_dir or not infra_dir.exists():
        print(f"ERROR: infra/{args.cloud}/ not found", file=sys.stderr)
        sys.exit(1)

    # Pin the Pulumi state backend for THIS deployment before any pulumi call, so
    # another project's `pulumi login` on this machine cannot re-point us at its
    # bucket (core/pulumi_backend.py; incident 2026-10-26).
    from core.pulumi_backend import pin_backend
    backend = pin_backend(args.cloud)
    if backend:
        print(f"  Pulumi backend: {backend}")

    dispatch = {
        "up":      lambda: action_up(args.stack, args.cloud,
                                     allow_deletes=args.allow_deletes),
        "build":   lambda: action_build(args.stack, args.cloud),
        "secrets": lambda: action_secrets(args.stack, args.cloud),
        "refresh": lambda: action_refresh(args.stack, args.cloud),
        "verify":  lambda: action_verify(args.stack, args.cloud),
        "grants":  lambda: action_grants(args.stack, args.cloud),
        "migrate": lambda: action_migrate(args.stack, args.cloud, fatal=True),
        "status":  lambda: action_status(args.stack, args.cloud),
        "halt":     lambda: action_halt(args.stack, args.cloud),
        "resume":   lambda: action_resume(args.stack, args.cloud),
        "all":      lambda: action_all(args.stack, args.cloud),
        "undeploy": lambda: action_undeploy(args.stack, args.cloud),
        "destroy":  lambda: action_destroy(args.stack, args.cloud),
        "reauth":   lambda: action_reauth(args.stack, args.cloud),
    }
    dispatch[args.action]()

if __name__ == "__main__":
    main()
