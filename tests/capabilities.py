"""What this machine can actually reach — so no suite is opt-in.

Every gated suite used to require the operator to *remember* an env var
(`GMAIL_LIVE`, `GRAPH_LIVE`, `SIPP_CLOUD_TESTS`, `TERMS_INGEST_INTEGRATION`,
`--live`). That is opt-in by construction, and opt-in coverage is coverage that
does not run: the Gmail live suite sat unexecuted from the day it was written,
and `test_db_mcp_e2e`'s T5 skipped for a credential it already had.

The rule here is the inverse. A suite runs whenever its prerequisites are
genuinely present, and skips ONLY when something real is missing — naming
exactly what, so the reason is actionable instead of "set FOO=1".

Each function returns **""** when the suite can run, or a short reason string
when it cannot. That shape plugs straight into
``pytest.mark.skipif(bool(reason), reason=reason)``.

An env var is still honoured where one exists, but only as an OVERRIDE
(pointing at a different endpoint/mailbox), never as the switch that decides
whether the suite runs at all — that distinction is what made T5's gate wrong.
"""
from __future__ import annotations

import functools
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env_file(name: str, prefixes: tuple[str, ...] = ()) -> None:
    """Load a gitignored KEY=VALUE env file from the repo root, if present.

    Credentials for the Graph suites live in `.env.graph.local` (gitignored).
    Requiring the operator to `set -a; . ./.env.graph.local` by hand is the
    same opt-in problem in a different costume, so load it automatically.
    Existing environment values always win, so an explicit export still
    overrides the file.

    `prefixes` limits the load to the variables a probe is asking about. The
    probes run inside the test process, so an unfiltered `.env.local` load put
    every secret in it — and DEPLOY_PROFILE=cloud — into the environment of
    every later test (2026-11-30: the scheduler test then registered zero
    jobs). `.env.local` must always be loaded with prefixes; it is parsed by
    core.env_local, its one reader (compose `$$` unescaping).
    """
    path = ROOT / name
    if name == ".env.local":
        assert prefixes, ".env.local must be loaded with prefixes (see docstring)"
        from core.env_local import read_env_local
        values = read_env_local(path)
    else:
        if not path.exists():
            return
        values = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    for key, value in values.items():
        if prefixes and not key.startswith(prefixes):
            continue
        if key and key not in os.environ:
            os.environ[key] = value


# ── Mail ────────────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=8)
def gmail_live_reason(purpose: str = "om") -> str:
    """Can we actually talk to Gmail as `purpose`?

    Deliberately does NOT look for `credentials/token-<purpose>.json`. Under
    `gmail_auth: "service_account"` there are no token files at all, and
    treating their absence as "unavailable" is exactly the misdiagnosis that
    left this suite unexecuted. Ask the factory instead, then make one cheap
    read-only call — the only thing that proves reachability.
    """
    try:
        from core.providers.mail import get_mail_provider
        provider = get_mail_provider(purpose=purpose)
    except Exception as exc:
        return f"Gmail unavailable: {type(exc).__name__}: {str(exc)[:120]}"
    if provider is None:
        return "Gmail unavailable: factory returned no provider"
    try:
        provider.fetch_messages(query="", max_results=1)
    except Exception as exc:
        return f"Gmail unreachable: {type(exc).__name__}: {str(exc)[:120]}"
    return ""


# ── Cross-cloud gating (multi-cloud deploy: gcp / aws / azure) ────────────────
#
# `deploy.py --cloud {gcp,aws,azure}` means a stack's infra lives under exactly
# one of `infra/gcp|aws|azure/`. A live suite that only exercises a DIFFERENT
# cloud's ecosystem (Microsoft Graph/Azure AD, AWS Secrets Manager, ...) has no
# reason to be attempted against a target deployed on another cloud — found via
# the 2026-08-22 cloud stress run: `tests/live/test_graph_live.py` and
# `test_graph_mail_live.py` both ran (their credentials were merely PRESENT,
# not validated) against a target deployed entirely on GCP, and failed loudly
# on `azure.core.exceptions.ClientAuthenticationError` — a real but irrelevant
# external-auth failure, not a signal about anything this repo's dual-target
# work is responsible for.


@functools.lru_cache(maxsize=1)
def deployed_cloud_provider() -> str:
    """Which cloud this tenant's deployment runs on: the one whose
    `infra/<cloud>/Pulumi.<stack>.yaml` exists for the resolved stack. It is
    never hardcoded, and never guessed from mail_provider (a tenant's mail
    backend is a separate axis from its infra host). Returns ``""`` when no
    matching stack config is found. "Unknown" means don't gate; it never
    means "assume gcp".

    It answers the same under either test target. The local stack is the DR/dev
    copy of that deployment, not a deployment of its own. Until 2026-11-30 this
    returned ``""`` unless SIPP_TEST_TARGET=cloud, so a plain local run had no
    cross-cloud gate at all. The Graph suites then ran against a torn-down
    Azure tenant on every run (27 failures), and the GCP suite was skipped.
    """
    from tests.target import CLOUD_STACK
    found = [cloud for cloud in ("gcp", "aws", "azure")
             if (ROOT / "infra" / cloud / f"Pulumi.{CLOUD_STACK}.yaml").exists()]
    return found[0] if len(found) == 1 else ""


# Kept for callers of the old name; it no longer depends on the test target.
target_cloud_provider = deployed_cloud_provider


def cross_cloud_reason(required_cloud: str) -> str:
    """Skip reason when a live suite only makes sense for `required_cloud`'s
    ecosystem but this tenant's deployment runs on a different cloud. It
    returns "" when the deployed cloud cannot be determined, so it fires only
    when we POSITIVELY know the two disagree.
    """
    deployed = deployed_cloud_provider()
    if not deployed or deployed == required_cloud:
        return ""
    return (f"this deployment runs on {deployed!r}, not {required_cloud!r} "
            "(infra/<cloud>/Pulumi.<stack>.yaml), so the "
            f"{required_cloud} live tests don't apply")


@functools.lru_cache(maxsize=1)
def graph_reason() -> str:
    """Are Microsoft Graph app-only credentials present?

    Reachability is proven by the suites' own fixtures; this only checks that
    the credentials and the target exist, which is what used to be spelled
    `GRAPH_LIVE=1`.
    """
    cross = cross_cloud_reason("azure")
    if cross:
        return cross
    load_env_file(".env.graph.local")
    missing = [k for k in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET")
               if not os.environ.get(k)]
    if missing:
        return (f"Microsoft Graph credentials absent: {', '.join(missing)} "
                "(put them in .env.graph.local)")
    try:
        import msgraph  # noqa: F401
        from azure.identity import DefaultAzureCredential  # noqa: F401
    except ImportError as exc:
        return f"msgraph-sdk / azure-identity not installed: {exc}"
    return ""


@functools.lru_cache(maxsize=1)
def graph_mailbox_reason() -> str:
    """Graph credentials PLUS a named mailbox (`/me` is unusable app-only)."""
    reason = graph_reason()
    if reason:
        return reason
    if not os.environ.get("TEST_GRAPH_MAILBOX", "").strip():
        return ("TEST_GRAPH_MAILBOX not set — an app-only token has no /me, so "
                "the mailbox must be named (put it in .env.graph.local)")
    return ""


# ── Databases ───────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=1)
def database_reason(db: str = "office_manager") -> str:
    """Is the Postgres this suite writes to actually reachable?"""
    try:
        from db.connection import get_connection
        with get_connection(db) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:
        return f"database {db!r} unreachable: {type(exc).__name__}: {str(exc)[:120]}"
    return ""


# ── Cloud-sql-proxy reachability (DUAL-TARGET, Sections 4 & 7) ────────────────
#
# A bare pytest run under `SIPP_TEST_TARGET=cloud` has no compose `cloudsql-proxy`
# sidecar; suites that need the cloud database launch their own via
# `tests/target.ensure_cloud_proxy()`. Whether that can possibly work is a
# reachability question, so it belongs here — returns "" when the prerequisites
# are present, or a *which-target* reason naming exactly what is missing. Keeping
# it behind this module (not inline in the fixture) means a cloud-target DB skip
# reads "Cloud SQL proxy unreachable for stack acme", never the local-flavored
# "run docker compose up" text.
@functools.lru_cache(maxsize=2)
def cloud_sql_proxy_reason() -> str:
    """Can we launch a cloud-sql-proxy for the current cloud target?

    Importing this under target=local returns "" (no proxy needed) so callers
    don't have to branch; when a cloud run happens to set it, this still answers
    honestly rather than claiming the local stacks are the target.
    """
    from tests.target import current_target, cloud_sql_instance
    if current_target() != "cloud":
        return ""
    # cloud-sql-proxy binary
    from tests import target
    if not target._proxy_binary():
        return (
            "cloud-sql-proxy not found (expected scripts/cloud-sql-proxy or on "
            "PATH) — needed to reach Cloud SQL for the cloud target"
        )
    # instance must resolve (env override, pulumi config, or project:region:sipp-db)
    try:
        instance = cloud_sql_instance()
        if not instance or ":" not in instance:
            return f"cannot resolve Cloud SQL instance for stack acme (got {instance!r})"
    except Exception as exc:
        return f"cannot resolve Cloud SQL instance for stack acme: {type(exc).__name__}: {str(exc)[:120]}"
    # ADC must be present — the proxy and the Secret Manager password both use it.
    if not _adc_available():
        return ("gcloud/ADC unavailable — cloud-sql-proxy needs Application Default "
                "Credentials (run: scripts/wsl2-gcloud-auth.py)")
    return ""


def _adc_available() -> bool:
    """Whether Application Default Credentials can mint a token (Python client
    path the cloud proxy and the Secret Manager password read actually use)."""
    def _probe():
        import google.auth
        import google.auth.transport.requests as req
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(req.Request())
        return creds.valid
    try:
        import threading
        box: dict = {}
        def _run():
            try:
                box["v"] = _probe()
            except Exception:
                box["v"] = False
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(20)
        return bool(box.get("v", False))
    except Exception:
        return False


# ── Plaid ───────────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=1)
def plaid_reason() -> str:
    """Are real Plaid credentials configured? The live checks are read-only
    (balances / account listings) — no money moves."""
    try:
        from core.config_loader import config_path
        path = config_path("plaid-config.json")
    except Exception as exc:
        return f"cannot resolve plaid-config.json: {exc}"
    if not path.exists():
        return f"{path.name} not found"
    try:
        import json
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return f"plaid-config.json unreadable: {exc}"
    for key in ("client_id", "secret"):
        value = str(cfg.get(key, "") or "")
        if not value or "CHANGE_ME" in value:
            return f"plaid-config.json has no real {key}"
    return ""


# ── Monitoring platforms ────────────────────────────────────────────────────


@functools.lru_cache(maxsize=1)
def alsoenergy_reason() -> str:
    """Can we obtain a validated AlsoEnergy token via the broker?"""
    try:
        from core.providers.monitoring.token_broker import load_ae_credentials
        load_ae_credentials()
    except RuntimeError as exc:
        return str(exc)
    return ""


@functools.lru_cache(maxsize=1)
def solaredge_reason() -> str:
    """Is at least one real SolarEdge API key configured? SolarEdge issues
    ONE KEY PER SITE, so keys live in config/local/energy-sources.json ->
    solaredge_api_keys (keyed by SolarEdge site id) or as
    SOLAREDGE_API_KEY_<siteId> env vars; the account-wide SOLAREDGE_API_KEY
    is a legacy single-key fallback. The live suite is read-only and counts
    its own requests against the 300/day/site budget."""
    load_env_file(".env.local", prefixes=("SOLAREDGE_API_KEY",))
    keys = solaredge_site_keys()
    if not keys and not os.environ.get("SOLAREDGE_API_KEY", ""):
        return ("no SolarEdge API keys configured — see "
                "config/local/energy-sources.json -> solaredge_api_keys "
                "(or the SOLAREDGE_API_KEY_<siteId> env-var fallback)")
    return ""


def solaredge_site_keys() -> dict[str, str]:
    """{solaredge_site_id: api_key} from config/local/energy-sources.json ->
    solaredge_api_keys AND SOLAREDGE_API_KEY_<siteId> env vars, real values
    only (CHANGEME placeholders excluded). Config keys win so the live suite
    runs without an .env.local copy of the same keys."""
    load_env_file(".env.local", prefixes=("SOLAREDGE_API_KEY",))
    out: dict[str, str] = {}
    try:
        from core.config_loader import config_path
        import json
        with open(config_path("energy-sources.json")) as f:
            cfg = json.load(f)
        for site_id, key in (cfg.get("solaredge_api_keys") or {}).items():
            if site_id == "_note" or not key:
                continue
            if "CHANGEME" not in str(site_id).upper():
                out[str(site_id)] = str(key)
    except Exception:
        pass
    for name, value in os.environ.items():
        if not name.startswith("SOLAREDGE_API_KEY_"):
            continue
        site_id = name[len("SOLAREDGE_API_KEY_"):]
        if value and "CHANGEME" not in site_id.upper():
            out.setdefault(site_id, value)   # config wins over env
    return out


@functools.lru_cache(maxsize=1)
def sma_reason(environment: str = "sandbox") -> str:
    """Are SMA (ennexOS / smaapis.de) OAuth client credentials configured?
    Sandbox first; production additionally needs per-plant owner consent
    (scripts/sma_consent.py)."""
    load_env_file(".env.local", prefixes=("SMA_",))
    for var in ("SMA_CLIENT_ID", "SMA_CLIENT_SECRET"):
        if not os.environ.get(var, ""):
            return f"no {var} configured (.env.local or environment)"
    return ""


# ── Google Cloud ────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=1)
def gcloud_reason() -> str:
    """Is gcloud installed AND authenticated?

    The cloud-deploy suite is read-only — it describes an already-deployed
    Cloud Run service and reads logs; it provisions nothing. So the honest gate
    is "can we reach that deployment", not an opt-in flag.
    """
    if not shutil.which("gcloud"):
        return "gcloud CLI not on PATH"
    try:
        out = subprocess.run(
            ["gcloud", "auth", "list", "--filter=status:ACTIVE",
             "--format=value(account)"],
            capture_output=True, text=True, timeout=60)
    except Exception as exc:
        return f"gcloud not usable: {type(exc).__name__}: {str(exc)[:80]}"
    if out.returncode != 0 or not out.stdout.strip():
        return "gcloud has no active account — run: gcloud auth login"
    return ""


@functools.lru_cache(maxsize=1)
def deploy_profile() -> str:
    """This deployment's profile: ``"local"`` (Docker compose) or ``"cloud"``.

    Read through ``scheduler.load_deploy_profile`` rather than reimplemented —
    one definition, readers import it, the same rule the repo applies to
    ``CRITICAL_CHECKS``. It resolves ``DEPLOY_PROFILE`` (default ``local``)
    against ``config/deploy.<name>.json``.
    """
    try:
        import scheduler
        return str((scheduler.load_deploy_profile() or {}).get("profile", "local")).lower()
    except Exception:
        return os.environ.get("DEPLOY_PROFILE", "local").strip().lower() or "local"


@functools.lru_cache(maxsize=1)
def cloud_dashboard_reason() -> str:
    """Whether the live Cloud Run dashboard suite applies to THIS deployment.

    Two ways to select the cloud run's target:

      * ``SIPP_TEST_TARGET=cloud`` (DUAL-TARGET single switch) — the operator
        has explicitly named the cloud deployment as this session's target;
        that is the same single-switch contract ``db_env()``/``api_client()``
        honour, so the suite RUNS. A wrong target still fails the tripwire if
        anything writes, and the per-suite fixtures still resolve/verify the
        actual deployment.
      * ``profile == "cloud"`` -> **runs, always.** Inside a cloud deployment
        this suite is the thing that proves the deployment works, so if gcloud
        is unauthenticated or the service is missing, that is a FAILURE worth
        seeing, not a skip to wave through.
      * Otherwise it runs whenever the tenant's stack is a GCP stack
        (``deployed_cloud_provider() == "gcp"``) and gcloud has an active
        account. It skips, naming why, when the deployment is on another cloud
        or gcloud is not signed in. Those are the only honest "does not apply
        here" reasons.

    Deliberately does NOT treat ``DASHBOARD_URL`` as evidence. The local
    Playwright e2e run exports ``DASHBOARD_URL=http://127.0.0.1:5050``, so
    honouring it would silently point the CLOUD suite at the local docker
    dashboard and pass — a false green, worse than the skip it replaces. The
    original gate's comment records that trap; keep it.
    """
    from tests.target import current_target
    if current_target() == "cloud":
        return ""
    if deploy_profile() == "cloud":
        return ""
    # Since the W5 cutover (2026-08-14) the GCP deployment IS production, and
    # this machine's compose stack is its DR/dev copy. The old gate read
    # "profile local" as "Docker compose is the production runtime, so there is
    # no Cloud Run deployment", which stopped being true at the cutover and
    # left the target platform's own suite skipped on every plain run.
    deployed = deployed_cloud_provider()
    if deployed != "gcp":
        return (f"this deployment runs on {deployed or 'an undetermined cloud'!r}; "
                "the Cloud Run suite applies only to a GCP stack "
                "(infra/gcp/Pulumi.<stack>.yaml)")
    return gcloud_reason()


def chromium_launch_failure(exc: BaseException) -> str:
    """A one-line, actionable reason Chromium refused to launch.

    The raw Playwright error is multi-line and buries the cause:

        BrowserType.launch: Target page, context or browser has been closed
        Browser logs:

        <launching> /home/.../chrome-headless-shell ...
        [pid=78542][err] ...: error while loading shared libraries:
        libnspr4.so: cannot open shared object file: No such file or directory

    Only the last of those tells an operator what to install, so prefer it when
    present and otherwise fall back to the first line. Shared with
    ``test_cloud_deploy.py``'s browser fixture so both report identically.
    """
    text = str(exc)
    for line in text.splitlines():
        if "error while loading shared libraries" in line:
            return f"playwright Chromium cannot launch — {line.strip()}"
    first = text.splitlines()[0].strip() if text.strip() else type(exc).__name__
    return f"playwright Chromium cannot launch — {first[:200]}"


@functools.lru_cache(maxsize=1)
def chromium_launch_reason() -> str:
    """Whether Playwright's Chromium can actually LAUNCH on this machine.

    ``Path(executable_path).exists()`` is NOT the bar, and that weaker check is
    what let a suite report 10 ERRORS — not skips — on a host with no dashboard
    defect at all (measured 2026-09-24). The binary was present; its shared
    libraries were not:

        libnspr4.so, libnss3.so, libnssutil3.so, libasound.so.2 => not found

    (``playwright install-deps chromium``, or the distro packages, supply
    them.) So a real headless launch is attempted: like ``gmail_live_reason``
    making one cheap read-only call, that is the only thing that proves it.
    """
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            path = p.chromium.executable_path
            if not Path(path).exists():
                return f"playwright Chromium not installed (expected at {path})"
            browser = p.chromium.launch(headless=True)
            browser.close()
    except Exception as e:
        return chromium_launch_failure(e)
    return ""


@functools.lru_cache(maxsize=1)
def autonomous_regressions_reason() -> str:
    """Whether the autonomous regression suite can run against THIS deployment.

    Reuses ``cloud_dashboard_reason()`` and keeps its deliberate refusal to
    trust ``DASHBOARD_URL`` — honouring it would point the cloud suite at local
    Docker and produce a false green. Adds a Chromium check: the regressions
    are pytest-playwright tests and need a browser that actually RUNS (see
    ``chromium_launch_reason`` — a present binary was not enough).
    """
    reason = cloud_dashboard_reason()
    if reason:
        return reason
    return chromium_launch_reason()


@functools.lru_cache(maxsize=1)
def orchestrator_llm_reason() -> str:
    """Whether the orchestrator's LLM (Gemini) is available.

    Checks for GEMINI_API_KEY in the environment. The orchestrator's LLM
    is configured via autotest_llm_provider / autotest_llm_model in config/llm.json
    and is completely separate from the product's LLM (Router/Supervisor/DataAnalyst).
    """
    if os.environ.get("GEMINI_API_KEY"):
        return ""
    return (
        "GEMINI_API_KEY not set. The orchestrator's LLM (RCA, patching) "
        "will fall back to heuristic analysis. Set GEMINI_API_KEY in the "
        "environment to enable LLM-in-the-loop analysis."
    )
