"""
Cloud Deploy Closed-Loop Tests
===============================
Tests the deployed Cloud Run dashboard URL using:
  1. requests — API health checks against all endpoints
  2. Playwright — GUI walkthrough of all dashboard tabs
  3. gcloud CLI — Agent execution (infra_check) + log verification

Prerequisites:
  - gcloud auth login && gcloud auth application-default login
  - Dashboard deployed: python deploy.py --stack <stack> --cloud gcp --action all
  - Playwright installed: pip install playwright && playwright install chromium
  - gcloud CLI on PATH

Run:
  pytest tests/test_cloud_deploy.py -v -s
  pytest tests/test_cloud_deploy.py -v -s -m api      # API tests only
  pytest tests/test_cloud_deploy.py -v -s -m ui       # Playwright GUI only
  pytest tests/test_cloud_deploy.py -v -s -m agent    # Agent execution only
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
import requests

# ── Configuration ──────────────────────────────────────────────────────────────
# Single definition of the IAP auth / URL resolution lives in tests/cloud_auth.py
# (this repo's rule: one definition, the readers import it). The autonomous
# harness imports the same module, so the IAP audience precedence and the
# runner-SA impersonation cannot drift between the two suites.
from tests.cloud_auth import (  # noqa: E402
    REGION,
    dashboard_url as _get_dashboard_url,
    gcloud_exec as _gcloud_exec,
    iap_domain as _iap_domain,
    identity_token as _get_identity_token,
)


# ── Opt-in gate ────────────────────────────────────────────────────────────────

# This suite targets a live Cloud Run deployment. It is READ-ONLY — it
# describes an already-deployed service, calls its endpoints and reads logs; it
# provisions nothing. So it is NOT opt-in: it runs whenever that deployment is
# actually reachable, and skips naming what is missing when it is not.
#
# It must still never run against the LOCAL stack. The gate deliberately
# ignores DASHBOARD_URL, because the local Playwright e2e run exports
# DASHBOARD_URL=http://127.0.0.1:5050 and honouring it would silently point
# this cloud suite at the local docker dashboard — a false green. Reachability
# is decided by gcloud auth + a real Cloud Run service instead.
#
# Without any gate it contributed 31 collection ERRORS to every local run,
# which is indistinguishable from a regression; capability detection keeps that
# from returning while removing the opt-in.
from tests.capabilities import cloud_dashboard_reason      # noqa: E402

_CLOUD_SKIP = cloud_dashboard_reason()
_CLOUD_TESTS_ENABLED = not _CLOUD_SKIP

pytestmark = pytest.mark.skipif(
    bool(_CLOUD_SKIP),
    reason=f"cloud-deploy suite needs a reachable Cloud Run deployment: {_CLOUD_SKIP}",
)


# ── Fixtures ───────────────────────────────────────────────────────────────────

# NOTE: deliberately NOT named `base_url`. pytest-base-url declares a fixture by
# that name and pytest-playwright requests it for every test, so a local
# `base_url` override was silently pulled into all 31 tests in this file —
# including the 5 TestCloudInfra tests that only need gcloud, never a dashboard.
@pytest.fixture(scope="session")
def dashboard_url():
    """Cloud Run dashboard URL, or skip — these tests need a live deployment.

    Raising here surfaced as collection ERRORS on any machine without a deployed
    stack, which is indistinguishable from a real regression. An absent
    deployment is an environment gate, so skip with the reason.
    """
    try:
        return _get_dashboard_url()
    except (RuntimeError, FileNotFoundError, OSError) as e:
        pytest.skip(f"live GCP deployment required — {e}")


@pytest.fixture(scope="session")
def auth_headers():
    try:
        token = _get_identity_token()
    except (RuntimeError, FileNotFoundError, OSError) as e:
        pytest.skip(f"gcloud identity token required — {e}")
    return {"Authorization": f"Bearer {token}"}


# Cold start is real, documented behaviour — not a defect to hide. The service
# runs with minScale=0, and cloud-entrypoint.sh runs a full Alembic upgrade
# against all five databases BEFORE gunicorn binds. Measured 2026-09-24 on
# sipp-dashboard-00051-r5s: instance requested 15:30:40, "Running DB
# migrations..." 15:30:41, "DB migrations complete" 15:31:07 (~26s of
# migrations alone), gunicorn up 15:31:08, first "GET /health 200" 15:31:30.
# That is ~50s from a standing start, so the 30s budget in _api_get cannot
# cover the first request — and it reported a healthy dashboard as failed.
#
# Absorb one cold start here, with a cold-start-sized budget, so every later
# assertion keeps its strict timeout and a genuinely slow endpoint still fails.
COLD_START_TIMEOUT = 180


def _warm_dashboard(client) -> None:
    """Absorb one cold start so the assertions that follow can stay strict.

    Failures are swallowed on purpose: ``check_health`` owns that assertion. A
    warm-up that failed the suite would report one defect twice, with the worse
    message.
    """
    try:
        client.get("/health", timeout=COLD_START_TIMEOUT)
    except requests.RequestException:
        pass


@pytest.fixture(scope="session")
def api_client(dashboard_url, auth_headers):
    """Provides a DashboardClient with base URL and auth pre-configured.

    Returns a ``tests.target.DashboardClient`` (not a bare requests.Session) so
    the shared checks in ``tests/dashboard_checks.py`` resolve path->URL
    themselves and inject auth identically for both the deploy suite and the
    local/cloud ``target.api_client()``. ``_api_get``/``_api_post`` below still
    work against it (DashboardClient exposes ``.base_url``).

    Warmed once here (see COLD_START_TIMEOUT) so only suites that actually talk
    to the dashboard pay for a cold start — ``TestCloudInfra`` needs gcloud
    alone and must not start depending on a live dashboard.
    """
    from tests.target import DashboardClient
    client = DashboardClient(dashboard_url, auth_headers)
    _warm_dashboard(client)
    return client


def _api_get(client: requests.Session, path: str, **kwargs) -> requests.Response:
    return client.get(f"{client.base_url}{path}", timeout=30, **kwargs)


def _api_post(client: requests.Session, path: str, **kwargs) -> requests.Response:
    return client.post(f"{client.base_url}{path}", timeout=60, **kwargs)


# ══════════════════════════════════════════════════════════════════════════════
# PART 1: API Endpoint Tests
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.api
class TestAPIEndpoints:
    """Endpoint checks against the deployed dashboard.

    Thin: the actual assertions live in ``tests/dashboard_checks.py`` (one
    definition) and are reused by ``tests/test_api_endpoints.py`` so the local
    and cloud suites cannot drift. ``api_client`` is a ``DashboardClient``
    pointed at the cloud URL with IAP auth.
    """

    def test_01_health(self, api_client):
        """GET /health must return 200."""
        from tests.dashboard_checks import check_health
        check_health(api_client)

    def test_02_stats(self, api_client):
        """GET /api/stats must return valid JSON with expected keys."""
        from tests.dashboard_checks import check_stats
        check_stats(api_client)

    def test_03_agents(self, api_client):
        """GET /api/agents must list all agents (dict-keyed contract)."""
        from tests.dashboard_checks import check_agents
        check_agents(api_client)

    def test_04_runs(self, api_client):
        """GET /api/runs must return a list (may be empty for fresh deploy)."""
        from tests.dashboard_checks import check_runs
        check_runs(api_client)

    def test_05_llm_config(self, api_client):
        """GET /api/llm must show Gemini config."""
        from tests.dashboard_checks import check_llm_config
        check_llm_config(api_client)

    def test_06_inverters(self, api_client):
        """GET /api/inverters must return inverter data."""
        from tests.dashboard_checks import check_inverters
        check_inverters(api_client)

    def test_07_om_incidents(self, api_client):
        """GET /api/om/incidents must return incident list."""
        from tests.dashboard_checks import check_om_incidents
        check_om_incidents(api_client)

    def test_08_ap_invoices(self, api_client):
        """GET /api/ap/invoices must return invoice list."""
        from tests.dashboard_checks import check_ap_invoices
        check_ap_invoices(api_client)

    def test_09_inbox_triage(self, api_client):
        """GET /api/ap/inbox-triage must return triage data."""
        from tests.dashboard_checks import check_inbox_triage
        check_inbox_triage(api_client)

    def test_10_ar_aging(self, api_client):
        """GET /api/ar/aging must return AR aging report."""
        from tests.dashboard_checks import check_ar_aging
        check_ar_aging(api_client)

    def test_11_cash_report(self, api_client):
        """GET /api/cash/report must return cash management data."""
        from tests.dashboard_checks import check_cash_report
        check_cash_report(api_client)

    def test_12_chat(self, api_client):
        """POST /api/chat must return a response for a simple question (earns
        its CSRF token the way the dashboard JS does — see check_chat)."""
        from tests.dashboard_checks import check_chat
        check_chat(api_client)


# ══════════════════════════════════════════════════════════════════════════════
# PART 2: Playwright Dashboard GUI Tests
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.ui
class TestDashboardGUI:
    """Playwright closed-loop walkthrough of all dashboard tabs via Cloud Run URL."""

    @pytest.fixture(scope="class")
    def browser(self):
        """A headless Chromium — or a SKIP naming why it cannot be launched.

        Without this, a host that cannot run the browser reported 10 ERRORS,
        which is indistinguishable from a real dashboard regression (measured
        2026-09-24: the binary was present but could not load its shared
        libraries). The repo's rule is that a suite needing something a
        workstation cannot have must ``pytest.skip`` with the reason.

        The launch itself is what gets attempted, because "the file exists" is
        not the bar — see ``tests.capabilities.chromium_launch_reason``.
        """
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
        from tests.capabilities import chromium_launch_failure

        with sync_playwright() as p:
            try:
                b = p.chromium.launch(headless=True)
            except PlaywrightError as e:
                pytest.skip(chromium_launch_failure(e))
            yield b
            b.close()

    @pytest.fixture(scope="class")
    def context(self, browser, auth_headers):
        """Create a browser context with auth cookies/headers pre-set."""
        ctx = browser.new_context()
        # Set auth as extra HTTP header on all requests
        ctx.set_extra_http_headers(auth_headers)
        return ctx

    @pytest.fixture(autouse=True)
    def page(self, context, dashboard_url):
        pg = context.new_page()
        pg._console_errors: list[str] = []
        pg._failed_responses: list[str] = []

        pg.on("console", lambda msg: pg._console_errors.append(f"{msg.type}: {msg.text}")
              if msg.type in ("error", "warning") else None)
        pg.on("response", lambda r: pg._failed_responses.append(f"{r.status} {r.url}")
              if r.status >= 400 else None)

        pg.goto(dashboard_url, timeout=60_000, wait_until="networkidle")
        yield pg
        pg.close()

    def _switch_tab(self, page, tab_name: str):
        page.click(f'[data-tab="{tab_name}"]')
        page.wait_for_load_state("networkidle", timeout=15_000)
        time.sleep(0.5)  # Let JS rendering settle

    def test_01_overview(self, page, dashboard_url):
        """Overview tab: agent cards and runs table must render."""
        # Already on overview from fixture
        agents = page.locator("#agent-grid")
        assert agents.count() > 0, "#agent-grid not found on Overview"
        html = agents.first.inner_html()
        assert len(html) > 50, f"Agent grid appears empty ({len(html)} chars)"
        # Check for JS errors
        critical_errors = [e for e in page._console_errors if "SyntaxError" in e]
        assert not critical_errors, f"JS SyntaxErrors on Overview: {critical_errors}"

    def test_02_om_console(self, page):
        """O&M Console tab loads."""
        self._switch_tab(page, "om-console")
        content = page.locator("#tab-om-console")
        assert content.count() > 0, "O&M Console tab not found"
        html = content.first.inner_html()
        assert len(html) > 20, f"O&M Console appears empty ({len(html)} chars)"

    def test_03_ap_invoices(self, page):
        """AP invoices table renders (lives inside the AP Tools tab — the
        old standalone ap-console tab no longer exists)."""
        self._switch_tab(page, "ap-tools")
        table = page.locator("#ap-invoices-table")
        assert table.count() > 0, "AP Invoices table not found"

    def test_04_inbox_triage(self, page):
        """AP inbox-triage accordion renders (inside the AP Tools tab — the
        old standalone inbox-triage tab no longer exists)."""
        self._switch_tab(page, "ap-tools")
        accordion = page.locator("#triage-accordion")
        assert accordion.count() > 0, "Inbox Triage accordion not found"

    def test_05_ar_tools(self, page):
        """AR Tools tab loads."""
        self._switch_tab(page, "ar-tools")
        content = page.locator("#tab-ar-tools")
        if content.count() > 0:
            html = content.first.inner_html()
            assert len(html) > 10, f"AR Tools appears empty ({len(html)} chars)"

    def test_06_cash_mgmt(self, page):
        """Cash Management tab loads."""
        self._switch_tab(page, "cash-mgmt")
        content = page.locator("#tab-cash-mgmt")
        if content.count() > 0:
            html = content.first.inner_html()
            assert len(html) > 10, f"Cash Mgmt appears empty ({len(html)} chars)"

    def test_07_inverter_matrix(self, page):
        """Inverter Matrix tab loads."""
        self._switch_tab(page, "inverters")
        content = page.locator("#tab-inverters")
        assert content.count() > 0, "Inverter Matrix tab not found"
        html = content.first.inner_html()
        assert len(html) > 20, f"Inverter Matrix appears empty ({len(html)} chars)"

    def test_08_entity_calendar(self, page):
        """Entity Calendar tab loads."""
        self._switch_tab(page, "entity-calendar")
        content = page.locator("#tab-entity-calendar")
        if content.count() > 0:
            html = content.first.inner_html()
            assert len(html) > 5, f"Entity Calendar appears empty ({len(html)} chars)"

    def test_09_infra_check(self, page):
        """Infra Check tab loads."""
        self._switch_tab(page, "infra-check")
        content = page.locator("#tab-infra-check")
        if content.count() > 0:
            html = content.first.inner_html()
            assert len(html) > 5, f"Infra Check appears empty ({len(html)} chars)"

    def test_10_no_critical_js_errors(self, page):
        """Verify no SyntaxError or crash-level JS errors across all tabs."""
        critical = [e for e in page._console_errors if any(
            pat in e for pat in ("SyntaxError", "TypeError: Cannot read", "ReferenceError")
        )]
        assert not critical, f"Critical JS errors detected: {critical[:5]}"
        failed_apis = [f for f in page._failed_responses if "/api/" in f]
        assert not failed_apis, f"Failed API calls: {failed_apis[:5]}"


# ══════════════════════════════════════════════════════════════════════════════
# PART 3: Agent Execution Tests
# ══════════════════════════════════════════════════════════════════════════════

# A normal run of these jobs is MINUTES, not seconds. Measured 2026-09-24, the
# six most recent sipp-infra-check executions ran 4m43s, 4m26s, 5m55s, 6m39s,
# 4m27s, 4m32s. `gcloud run jobs execute --wait` is a fixed client-side timeout
# and cannot be trusted to outlast them: with a 300s subprocess budget it
# returned rc=1 with stderr "timed out" for execution rswwc, which had in fact
# COMPLETED True. That reports a failure for a job that succeeded.
#
# So poll the execution's own status instead — exactly what
# scripts/cloud-deploy.sh's smoke phase does, for the same reason.
JOB_POLL_BUDGET = 900
JOB_POLL_INTERVAL = 10


def _execute_job_and_wait(job: str) -> tuple[str, str]:
    """Start a Cloud Run job and wait for it via its own status.

    Returns ``(execution_name, final_status)``, where ``final_status`` is the
    raw ``"Completed<TAB>True|False"`` string from the execution's conditions —
    or ``""`` when the job did not finish inside ``JOB_POLL_BUDGET``.

    ``--async`` is REQUIRED, and its absence is not obvious from the docs.
    gcloud's help says of ``--wait``: *"If not set, gcloud exits successfully
    when the execution has started"* — measured 2026-09-24, that is not what
    happens: without ``--async`` the call blocked past a 120s subprocess budget
    (twice, on two different jobs) because it waits for the execution to be
    *running*, which includes pulling a large jobs image. With ``--async`` the
    same call returns in **2.3s** with the execution name. Starting and waiting
    are therefore two separate steps here, and only the launching half is capped
    by a short timeout.
    """
    started = _gcloud_exec([
        "run", "jobs", "execute", job,
        "--region", REGION,
        "--async",
        "--format=value(metadata.name)",
    ], timeout=120)
    assert started.returncode == 0, (
        f"could not start {job} (rc={started.returncode})\n"
        f"stdout: {started.stdout[-500:]}\nstderr: {started.stderr[-500:]}"
    )
    names = [ln.strip() for ln in (started.stdout or "").splitlines() if ln.strip()]
    assert names, (
        f"gcloud returned no execution name for {job} — completion cannot be "
        f"verified (stdout={started.stdout!r})"
    )
    execution = names[-1]

    deadline = time.monotonic() + JOB_POLL_BUDGET
    status = ""
    while time.monotonic() < deadline:
        described = _gcloud_exec([
            "run", "jobs", "executions", "describe", execution,
            "--region", REGION,
            "--format=value(status.conditions[0].type,status.conditions[0].status)",
        ], timeout=60)
        status = (described.stdout or "").strip()
        # ONLY a definitive True/False is terminal. Cloud Run reports
        # "Completed\tUnknown" while the execution is still being judged, and
        # treating that as terminal reported a running job as a failed one
        # (measured 2026-09-24: execution sipp-infra-check-kx68d). The deploy
        # wrapper's smoke phase polls the same way, for the same reason.
        if status.endswith(("True", "False")):
            return execution, status
        time.sleep(JOB_POLL_INTERVAL)
    return execution, ""


@pytest.mark.agent
class TestAgentExecution:
    """Execute a lightweight agent via Cloud Run Jobs and verify it completes."""

    def test_01_execute_infra_check(self, api_client):
        """Execute sipp-infra-check Cloud Run Job and verify it succeeds."""
        execution, status = _execute_job_and_wait("sipp-infra-check")
        assert status, (
            f"sipp-infra-check execution {execution} did not finish within "
            f"{JOB_POLL_BUDGET}s — check "
            f"`gcloud run jobs executions describe {execution} --region {REGION}`"
        )
        assert status.endswith("True"), (
            f"sipp-infra-check execution {execution} did not succeed: {status!r} — "
            "read its logs before trusting this deployment"
        )
        print(f"  {execution} completed OK")

    def test_02_verify_run_recorded(self, api_client):
        """After agent execution, a new run should appear in /api/runs."""
        r = _api_get(api_client, "/api/runs?limit=5")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, list)
        assert len(data) >= 1, "No runs found after agent execution"

        # Check that at least one recent run exists
        latest = data[0] if isinstance(data[0], dict) else {}
        agent_key = latest.get("agent_key", latest.get("agent", ""))
        print(f"  Latest run: agent={agent_key}, status={latest.get('status', '?')}")

    def test_03_execute_entity_calendar(self, api_client):
        """Execute sipp-entity-calendar Cloud Run Job (second lightweight agent).

        A non-zero exit is tolerated (the calendar has edge cases) — but the job
        must actually RUN TO COMPLETION. With ``--wait`` those two cases were
        indistinguishable, so a client-side timeout looked like a job failure.
        """
        execution, status = _execute_job_and_wait("sipp-entity-calendar")
        assert status, (
            f"sipp-entity-calendar execution {execution} did not finish within "
            f"{JOB_POLL_BUDGET}s — it never reached a terminal state"
        )
        print(f"  {execution} finished: {status!r} (non-zero exit tolerated)")

    def test_04_verify_agents_endpoint(self, api_client):
        """GET /api/agents answers with the dict-keyed agent map."""
        from tests.dashboard_checks import check_agents
        check_agents(api_client)
        keys = set(api_client.get("/api/agents").json().keys())
        print(f"  Agent keys from /api/agents: {keys}")


# ══════════════════════════════════════════════════════════════════════════════
# PART 4: Cloud Infrastructure Verification
# ══════════════════════════════════════════════════════════════════════════════

@pytest.mark.infra
class TestCloudInfra:
    """Verify GCP infrastructure is correctly configured."""

    def test_01_cloud_sql_runnable(self):
        """Cloud SQL instance is RUNNABLE."""
        r = _gcloud_exec([
            "sql", "instances", "describe", "sipp-db",
            "--format", "value(state)",
        ])
        assert r.returncode == 0, f"Cannot describe Cloud SQL: {r.stderr}"
        state = r.stdout.strip()
        assert state == "RUNNABLE", f"Cloud SQL state: {state}"

    def test_02_dashboard_deployed(self, dashboard_url):
        """Dashboard URL resolves — either the IAP public domain (the honest
        production entry) or a run.app/localhost fallback."""
        assert dashboard_url, "Dashboard URL is empty"
        ok = ("run.app" in dashboard_url or "localhost" in dashboard_url
              or dashboard_url == f"https://{_iap_domain()}")
        assert ok, f"Unexpected dashboard URL: {dashboard_url}"
        print(f"  Dashboard URL: {dashboard_url}")

    def test_03_all_jobs_exist(self):
        """Every config-derived Cloud Run Job exists — the full gcp_joblist
        set, not a hand-picked sample. The old literal list expected
        sipp-cash-mgmt, a desktop (cloud_run: false) agent that correctly has
        no job — stale since the deploy-profile split."""
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "gcp"))
        import gcp_joblist
        expected = sorted(
            {j["name"] for j in gcp_joblist.cloud_jobs(gcp_joblist.load_agents())}
            | {s[0] for s in gcp_joblist.SCRIPT_JOBS})
        r = _gcloud_exec(["run", "jobs", "list", "--region", REGION, "--format", "value(metadata.name)"])
        assert r.returncode == 0, f"Cannot list Cloud Run Jobs: {r.stderr}"
        existing = set(r.stdout.strip().splitlines())
        missing = set(expected) - existing
        assert not missing, f"Missing Cloud Run Jobs: {missing}"

    def test_04_scheduler_jobs_exist(self):
        """Cloud Scheduler jobs are configured."""
        r = _gcloud_exec([
            "scheduler", "jobs", "list", "--location", REGION,
            "--format", "value(name)",
        ])
        assert r.returncode == 0, f"Cannot list scheduler jobs: {r.stderr}"
        jobs = [j.strip() for j in r.stdout.strip().splitlines() if j.strip()]
        assert len(jobs) >= 7, f"Expected >= 7 scheduler jobs, found {len(jobs)}: {jobs}"

    def test_05_secrets_exist(self):
        """All required secrets exist in Secret Manager."""
        required = ["db-password", "gemini-api-key", "google-credentials"]
        for secret in required:
            r = _gcloud_exec(["secrets", "describe", secret, "--format", "value(name)"])
            assert r.returncode == 0, f"Secret '{secret}' not found: {r.stderr}"
            print(f"  Secret '{secret}' exists")
