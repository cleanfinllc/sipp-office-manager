"""
Shared cloud auth / URL resolution for the live Cloud Run suites.

Single definition for the IAP audience precedence, dashboard URL resolution
and identity-token minting. ``tests/test_cloud_deploy.py`` and the autonomous
harness (``tests/autonomous/``) both import from here — this repo's rule is
*one definition, the readers import it*. The IAP audience precedence
(``IAP_CLIENT_ID`` env → ``pulumi config get sipp:iapProgrammaticClientId`` →
backend ``oauth2ClientId``) is pinned by ``tests/unit/test_gcp_deploy_guards.py``.

Prerequisites:
  - python3 scripts/wsl2-gcloud-auth.py  (both flows, --no-launch-browser —
    the browser-launching forms hang on WSL2)
  - Dashboard deployed: python deploy.py --stack <stack> --cloud gcp --action all
  - roles/iam.serviceAccountTokenCreator on sipp-runner@<project> for the operator
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path


def _stack() -> str:
    from tests.target import default_stack
    return default_stack()


# ── ADC-driven CLI-token fallback ────────────────────────────────────────────
#
# Google Workspace's "Google Cloud session control" org policy periodically
# demands a REAUTHENTICATION challenge on gcloud's own user-token credential
# store, independent of the OAuth refresh token's normal lifetime:
#
#   ERROR: (gcloud.auth.print-access-token) There was a problem refreshing
#   your current auth tokens: Reauthentication failed. cannot prompt during
#   non-interactive execution.
#
# ADC (``gcloud auth application-default login``) is a SEPARATE credential
# store, and deploy.py measured it surviving that exact challenge when the
# user token didn't (2026-08-17, mid-deploy). When that holds, minting a
# fresh access token from ADC and exporting it as ``CLOUDSDK_AUTH_ACCESS_TOKEN``
# makes every subsequent ``gcloud`` subprocess use it directly instead of
# consulting its own stale credential store — same mechanism as deploy.py's
# ``_refresh_cli_token_from_adc``/``_ensure_gcp_auth``, ported here because
# THIS module, not deploy.py, is what the cloud test suite and the autonomous
# harness actually shell out through, and it had none of this resilience.
#
# Two things this is NOT:
#   - Not a fix for the policy itself. It only bridges the (apparently more
#     common) case where the user token is caught but ADC isn't. Both stores
#     CAN expire together — measured live 2026-08-18 — and when they do, there
#     is no credential left to mint a bridging token from; the caller's
#     RuntimeError is the honest failure and an interactive
#     `scripts/wsl2-gcloud-auth.py` is the only way out.
#   - Not an interactive flow. This module is imported by pytest and by
#     non-interactive automation (Cline, the orchestrator); it must never
#     block on a login prompt. It silently does nothing when neither
#     credential store is usable, and lets the existing RuntimeErrors surface.
_CLI_TOKEN_CHECKED = False
_CLI_TOKEN_CHECKED_AT: float = 0.0
# How long a "the user token is healthy" decision may stand before it is
# re-probed. NOT "once per process", which was measured wrong on 2026-09-24:
# a suite that STARTED with a healthy user token and ran for minutes hit the
# Workspace reauthentication challenge partway through, and because the check
# had already been recorded as done, the ADC bridge — the one thing that exists
# for exactly this — was never consulted again. Every later gcloud call failed
# with "Reauthentication failed. cannot prompt during non-interactive
# execution": 8 failures in tests/test_cloud_deploy.py, all from ONE unhealthy
# moment, including TestCloudInfra's gcloud-only checks. A TTL keeps the
# healthy path cheap (a multi-second probe is still not run per call, which is
# what the caching was for) while letting a mid-session death be recovered.
_CLI_TOKEN_RECHECK_SECONDS: float = 60.0
_CLI_TOKEN_FROM_ADC = False
_CLI_TOKEN_EXPIRY: float = 0.0

# Both the health probe and the ADC refresh are network calls this module does
# not control the internals of (gcloud's own retry/backoff; google-auth's HTTP
# client). Measured live 2026-08-18: with the credential in a bad enough state,
# google.auth.Credentials.refresh() did not raise quickly — it hung. A helper
# that documents itself as "must never block" and then blocks is worse than
# having no helper, so every risky call here runs under a hard wall-clock
# budget in a throwaway thread; on timeout it degrades exactly like a normal
# failure (returns False / None), it does not propagate a hang to the caller.
_BOUND_SECONDS = 20


def _bounded(fn, timeout: float = _BOUND_SECONDS, default=None):
    """Run fn() in a DAEMON thread with a hard wall-clock budget.

    Deliberately a raw daemon thread, not concurrent.futures.ThreadPoolExecutor:
    the executor's own __exit__/atexit machinery JOINS its worker threads
    before the interpreter can exit, so wrapping a genuinely-stuck call (no
    internal timeout, blocked in a socket read) in an executor still hangs the
    whole process at shutdown even though future.result(timeout=...) itself
    returns on time — measured live 2026-08-18, the first version of this
    helper reproduced the exact hang it was written to prevent. A daemon
    thread is never joined at exit; if fn() is still running when the budget
    expires, this function returns `default` anyway and the thread is
    abandoned to die with the process.
    """
    import threading
    box: dict = {}

    def _run():
        try:
            box["value"] = fn()
        except Exception:
            pass

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return default
    return box.get("value", default)


def _user_token_healthy() -> bool:
    # subprocess.run's own timeout kills the child (SIGKILL) on expiry, so
    # this needs no _bounded() wrapper — there is no unkillable thread here,
    # only a process that is actually terminated.
    try:
        r = subprocess.run(
            ["gcloud", "auth", "print-access-token"],
            capture_output=True, text=True, shell=sys.platform == "win32",
            timeout=_BOUND_SECONDS,
        )
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _refresh_cli_token_from_adc(force: bool = False) -> bool:
    """Mint an ADC access token into CLOUDSDK_AUTH_ACCESS_TOKEN.

    Returns whether a usable token is exported. An ADC access token lives
    about an hour; re-mint whenever the cached one is within five minutes of
    expiry so a long session (the convergence loop can run for a while) does
    not go stale partway through.
    """
    global _CLI_TOKEN_EXPIRY
    # The expiry cache is only good while the token is still exported: the
    # test suite's autouse fixture (tests/conftest.py) restores this variable
    # after each test, so a "fresh" cache must not vouch for a token that is
    # no longer in the environment.
    if (not force and time.time() < _CLI_TOKEN_EXPIRY - 300
            and os.environ.get("CLOUDSDK_AUTH_ACCESS_TOKEN")):
        return True

    def _refresh():
        import google.auth
        import google.auth.transport.requests as _gtr
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        creds.refresh(_gtr.Request())
        return creds

    creds = _bounded(_refresh, default=None)
    if creds is None:
        return False
    os.environ["CLOUDSDK_AUTH_ACCESS_TOKEN"] = creds.token
    expiry = getattr(creds, "expiry", None)
    _CLI_TOKEN_EXPIRY = (
        expiry.timestamp() if expiry is not None else time.time() + 3600
    )
    return True


def _ensure_cli_token_fresh() -> None:
    """Called once before every gcloud subprocess in this module.

    First call in each `_CLI_TOKEN_RECHECK_SECONDS` window: if the user token
    works, do nothing (the common healthy case). If it doesn't but ADC does,
    drive every later gcloud call in this process off a minted ADC token and say
    so once. If neither works, do nothing — the caller's own RuntimeError is the
    honest failure. This function must never raise, prompt, or block past
    `_BOUND_SECONDS` per underlying call, however the network or the credential
    store behaves.

    The window exists because a check that runs only ONCE leaves a token that
    dies mid-session unrecoverable — see `_CLI_TOKEN_RECHECK_SECONDS`.
    """
    global _CLI_TOKEN_CHECKED, _CLI_TOKEN_CHECKED_AT, _CLI_TOKEN_FROM_ADC
    if _CLI_TOKEN_FROM_ADC:
        _refresh_cli_token_from_adc()  # keep it from expiring mid-session
        return
    if (_CLI_TOKEN_CHECKED
            and time.monotonic() - _CLI_TOKEN_CHECKED_AT < _CLI_TOKEN_RECHECK_SECONDS):
        return
    # Set BEFORE the risky work: a timeout below must still leave this a checked
    # state, not a fresh multi-second hang on every subsequent call in the TTL.
    _CLI_TOKEN_CHECKED = True
    _CLI_TOKEN_CHECKED_AT = time.monotonic()
    if _user_token_healthy():
        return
    if _refresh_cli_token_from_adc(force=True):
        _CLI_TOKEN_FROM_ADC = True
        print(
            "tests/cloud_auth: gcloud user token needs reauthentication "
            "(Workspace session policy) — driving the CLI off ADC instead "
            "for this session. Run scripts/wsl2-gcloud-auth.py to clear the "
            "prompt itself.",
            file=sys.stderr,
        )


def _run(cmd: list[str], cwd: str | None = None,
        timeout: float = _BOUND_SECONDS) -> subprocess.CompletedProcess:
    """subprocess.run for gcloud/pulumi, with a hard timeout.

    Normalises a timeout to a CompletedProcess (returncode 1, empty output)
    rather than letting TimeoutExpired propagate, so every caller's existing
    ``r.returncode == 0`` / ``r.stdout.strip()`` check keeps working unchanged.

    This is the ONE seam every gcloud/pulumi subprocess call in this module
    goes through (test_every_gcloud_entry_point_goes_through_the_seam in
    tests/unit/test_cloud_auth_adc_fallback.py checks the source for it) —
    without it, a `gcloud run services describe` against a broken credential
    was measured live 2026-08-18 to take 20+ seconds beyond the token-refresh
    fallback's own bound, because gcloud's HTTP-API surfaces retry a 401
    before giving up, unlike the fast-failing `gcloud auth` subcommands.
    """
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            shell=sys.platform == "win32", cwd=cwd,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="timed out")


def tenant_project_id() -> str:
    """PROJECT_ID env override, else the tenant config — never a placeholder
    literal, which made every gcloud call here fail in a bare cloud shell."""
    val = os.environ.get("PROJECT_ID", "").strip()
    if val:
        return val
    try:
        from core.config_loader import tenant_project_id as _config_project_id
        return _config_project_id() or ""
    except Exception:
        return ""


PROJECT_ID = tenant_project_id()
REGION = os.environ.get("REGION", "us-central1")
DASHBOARD_SERVICE = "sipp-dashboard"
IAP_SA = f"sipp-runner@{PROJECT_ID}.iam.gserviceaccount.com"


def iap_domain() -> str:
    """The public dashboard domain behind the IAP load balancer, from the
    managed cert (IAP_DASHBOARD_DOMAIN overrides). Empty when no LB exists."""
    dom = os.environ.get("IAP_DASHBOARD_DOMAIN", "").strip()
    if dom:
        return dom
    _ensure_cli_token_fresh()
    r = _run(["gcloud", "compute", "ssl-certificates", "describe",
              "sipp-dashboard-cert", "--project", PROJECT_ID,
              "--format", "value(managed.domains[0])"])
    return r.stdout.strip() if r.returncode == 0 else ""


# Resolve the dashboard URL. The Cloud Run service has INTERNAL_LOAD_BALANCER
# ingress, so its run.app URL is unreachable from outside — the honest probe
# target is the IAP domain, which is what a browser actually reaches. run.app
# remains the fallback for a deployment without the LB.
def dashboard_url() -> str:
    url = os.environ.get("DASHBOARD_URL", "").strip()
    if url:
        return url.rstrip("/")
    dom = iap_domain()
    if dom:
        return f"https://{dom}"
    _ensure_cli_token_fresh()
    r = _run(["gcloud", "run", "services", "describe", DASHBOARD_SERVICE,
              "--region", REGION, "--project", PROJECT_ID,
              "--format", "value(status.url)"])
    url = r.stdout.strip()
    if not url:
        raise RuntimeError(
            "Cannot resolve dashboard URL. Set DASHBOARD_URL env var or ensure gcloud is authenticated."
        )
    return url.rstrip("/")


def identity_token() -> str:
    """Identity token for the resolved dashboard URL.

    Behind IAP the audience must be the backend's IAP OAuth client — not the
    dashboard's IAM allow-list — the runner SA, impersonated
    (the operator needs roles/iam.serviceAccountTokenCreator on it). A plain
    identity token only works against a directly-invokable run.app URL.

    Inside a Cloud Run job (CLOUD_RUN_JOB=1 — the truth; CLOUD_RUN=1 is set
    for local compose too) there is no gcloud session and no impersonation
    needed: the job already RUNS AS the runner SA, which is on the IAP
    allow-list, so the metadata server mints the IAP-audience token directly.
    """
    if os.environ.get("CLOUD_RUN_JOB"):
        audience = os.environ.get("IAP_CLIENT_ID", "").strip()
        if audience:
            import urllib.request
            req = urllib.request.Request(
                "http://metadata.google.internal/computeMetadata/v1/instance/"
                f"service-accounts/default/identity?audience={audience}",
                headers={"Metadata-Flavor": "Google"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                token = resp.read().decode().strip()
            if token:
                return token
            raise RuntimeError(
                "metadata server returned an empty identity token")
    _ensure_cli_token_fresh()
    if iap_domain() and not os.environ.get("DASHBOARD_URL", "").strip():
        # Google-managed IAP OAuth exposes no client id on the backend; the
        # audience is the console-created OAuth client registered as an IAP
        # programmatic client (deploy.py verify registers it). IAP_CLIENT_ID
        # env, else stack config via `pulumi config get`, else the backend's
        # oauth2ClientId for legacy custom-client deployments.
        client_id = os.environ.get("IAP_CLIENT_ID", "").strip()
        if not client_id:
            r = _run(["pulumi", "config", "get", "sipp:iapProgrammaticClientId",
                      "--stack", _stack()],
                     cwd=str(Path(__file__).resolve().parents[1] / "infra" / "gcp"))
            client_id = r.stdout.strip() if r.returncode == 0 else ""
        if not client_id:
            r = _run(["gcloud", "compute", "backend-services", "describe",
                      "sipp-dashboard-backend", "--global", "--project", PROJECT_ID,
                      "--format", "value(iap.oauth2ClientId)"])
            client_id = r.stdout.strip()
        if client_id:
            r = _run(["gcloud", "auth", "print-identity-token",
                      f"--impersonate-service-account={IAP_SA}",
                      f"--audiences={client_id}", "--include-email"])
            token = r.stdout.strip()
            if token:
                return token
            raise RuntimeError(
                f"Cannot mint an IAP token impersonating {IAP_SA}: "
                f"{(r.stderr or '').strip().splitlines()[-1] if r.stderr else 'unknown error'}"
            )
    r = _run(["gcloud", "auth", "print-identity-token"])
    token = r.stdout.strip()
    if not token:
        raise RuntimeError("Cannot get identity token. Run: python3 scripts/wsl2-gcloud-auth.py --user")
    return token


def gcloud_exec(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    """Run a gcloud command and return the result."""
    _ensure_cli_token_fresh()
    cmd = ["gcloud"] + args + ["--project", PROJECT_ID, "--quiet"]
    return _run(cmd, timeout=timeout)
