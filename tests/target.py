"""tests/target.py — the one place every suite asks "where am I pointed?".

The whole dual-target design (local vs cloud) hangs on this module being the
single source of truth for what ``SIPP_TEST_TARGET`` means and how each axis of
the test harness resolves under it. Nothing else should read that env var or
re-derive a "local vs cloud" connection on its own — same reason the repo keeps
``tests/cloud_auth.py`` as the single IAP-auth definition: two copies drift.

    SIPP_TEST_TARGET=local  (default)   the documented local baseline, zero flags
    SIPP_TEST_TARGET=cloud              opt-in read-only against the live stack

API
---
    current_target()      -> "local" | "cloud"   (never raises)
    is_cloud()            -> bool
    db_env(db, ...)       -> dict of DB_* env vars for that target
    dashboard_base_url()  -> base URL for the target
    api_client()          -> DashboardClient (requests based, auth ready)
    assert_writes_allowed(reason) -> skip gate for bucket-C suites (Section 6)

Cloud reachability (proxy not on PATH, no ADC, unresolved instance) is NOT an
opt-in decision — it is a genuine missing-prerequisite and therefore surfaces
as a skip reason through ``tests/capabilities.py`` (same "runs whenever its
prerequisites are present" rule as every other gated suite). A cloud-target
suite that needs the database asks for it through the ``cloud_db`` fixture so
the skip names exactly what is missing.
"""
from __future__ import annotations

import functools
import os
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent

# Local Docker Postgres ports — do not shuffle these between callers.
# 15433 belongs to the live local DR/dev stack (docker-compose.yml).
# 15434 belongs to the TEST-only stack (docker-compose.test.yml). The two were
# split after integration tests were found writing to the tenant DB on 15433;
# tests must never point the write-bearing suites at 15433.
LOCAL_DR_DB_PORT = 15433   # live local stack — read-only destination
LOCAL_TEST_DB_PORT = 15434  # test-only stack — the one tests write to

DEFAULT_DB_NAME = "office_manager"


def default_stack() -> str:
    """The Pulumi stack a cloud run targets: ``PULUMI_STACK``, else this
    deployment's ``tenant.json -> tenant_id`` (the stack is named after it).

    Never a literal: the tracked tree must not name the tenant, and a literal
    default would point every other deployment at someone else's stack.
    """
    env = os.environ.get("PULUMI_STACK", "").strip()
    if env:
        return env
    try:
        from core.config_loader import get_config
        tid = str((get_config("tenant") or {}).get("tenant_id") or "").strip()
    except Exception:  # noqa: BLE001 - a missing config tier is "no default"
        tid = ""
    return "" if (not tid or "CHANGE_ME" in tid) else tid


CLOUD_STACK = default_stack()


# ── Target selection ──────────────────────────────────────────────────────────


def current_target() -> str:
    """Which target this run is pointed at: ``local`` (default) or ``cloud``."""
    return os.environ.get("SIPP_TEST_TARGET", "local").strip().lower() or "local"


def is_cloud() -> bool:
    return current_target() == "cloud"


# ── Local DB env ──────────────────────────────────────────────────────────────


def _local_db_env(port: int) -> dict:
    """Local DB_* dict for the local stacks on 127.0.0.1:port."""
    return {
        "DB_HOST": "127.0.0.1",
        "DB_PORT": str(port),
        "DB_USER": "sipp_app",
        "DB_PASSWORD": "sipp_local",
        "DB_SSLMODE": "disable",
    }


def tenant_project_id() -> str:
    """Project id from env override, else the tenant config — never a literal.

    Mirrors ``tests/cloud_auth.tenant_project_id()``; kept here so ``db_env`` /
    ``cloud_sql_instance`` do not have to reach into ``core`` on their own and
    so this module stays importable without the app stack when a suite only
    wants ``current_target()``.
    """
    val = os.environ.get("PROJECT_ID", "").strip()
    if val:
        return val
    try:
        from core.config_loader import tenant_project_id as _config
        return _config() or ""
    except Exception:
        return ""


# ── Cloud SQL instance resolution ─────────────────────────────────────────────


def cloud_sql_instance() -> str:
    """Return the Cloud SQL connection name (``project:region:instance``).

    Resolution order — the ``never hardcode`` rule applies to test code too:
      1. ``CLOUD_SQL_INSTANCE`` env override (explicit operator intent wins).
      2. ``pulumi config get sipp:sqlInstance --stack <stack>`` (same pattern
         ``cloud_auth.identity_token`` uses for ``sipp:iapProgrammaticClientId``).
      3. Construct from the tenant project + region + well-known instance name,
         exactly as ``scripts/cloud-sql-proxy.py`` does. ``sipp-db`` is the same
         default the production proxy script uses, not a guess.
    """
    env = os.environ.get("CLOUD_SQL_INSTANCE", "").strip()
    if env:
        return env
    for key in ("sipp:sqlInstance", "sipp:dbInstance", "sipp:cloudSqlInstance"):
        r = subprocess.run(
            ["pulumi", "config", "get", key, "--stack", CLOUD_STACK],
            cwd=str(ROOT / "infra" / "gcp"),
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    project = tenant_project_id() or ""
    region = os.environ.get("REGION", "us-central1").strip() or "us-central1"
    return f"{project}:{region}:sipp-db"


# ── Cloud DB credentials ───────────────────────────────────────────────────────


def _proxy_binary() -> str | None:
    """The cloud-sql-proxy binary: repo-bundled ``scripts/cloud-sql-proxy`` (the
    same v2 binary the compose ``cloudsql-proxy`` sidecar and the operator
    helper use) first, then whatever is on PATH."""
    repo_bin = ROOT / "scripts" / "cloud-sql-proxy"
    if repo_bin.exists():
        return str(repo_bin)
    return shutil.which("cloud-sql-proxy")


def _cloud_password() -> str:
    """The DB password for a cloud-target connection.

    Read from the same source the production runtime uses: Secret Manager
    ``db-password`` via ADC. The secret *genuinely ends in a carriage return*
    — ``scripts/cloud-sql-proxy.py`` documents that stripping it causes
    "password authentication failed" — so it is read as raw bytes and only the
    single trailing ``\\n`` line terminator is removed; the embedded ``\\r`` is
    preserved. This is why we use the ``google.cloud.secretmanager`` client
    against ADC rather than ``cloud_auth.gcloud_exec``: that helper runs
    ``gcloud`` with ``text=True``, whose universal-newline translation destroys
    the ``\\r`` before we ever see it. Same decision the production proxy made.
    """
    pw = os.environ.get("DB_PASSWORD", "")
    if pw.strip():
        return pw.strip("\n")
    try:
        from google.cloud import secretmanager
        client = secretmanager.SecretManagerServiceClient()
        project = tenant_project_id()
        if not project:
            raise RuntimeError("no project id to locate the db-password secret")
        name = f"projects/{project}/secrets/db-password/versions/latest"
        resp = client.access_secret_version(request={"name": name})
        raw = resp.payload.data
        # raw is bytes; decode preserving the trailing \r, drop only a final \n.
        return raw.decode("utf-8").rstrip("\n")
    except Exception as exc:
        raise RuntimeError(
            f"Cannot resolve cloud DB password from Secret Manager: {exc} "
            f"(set DB_PASSWORD or run scripts/wsl2-gcloud-auth.py)"
        ) from exc


# ── Cloud proxy lifecycle (module singleton) ──────────────────────────────────


_proxy: dict = {"proc": None, "port": None}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_open(port: int, timeout: float = 1.0) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        try:
            return s.connect_ex(("127.0.0.1", port)) == 0
        except OSError:
            return False


def _cloud_db_env() -> dict:
    return {
        "DB_HOST": "127.0.0.1",
        "DB_PORT": str(_proxy["port"]),
        "DB_USER": "sipp_app",
        "DB_PASSWORD": _cloud_password(),
        "DB_SSLMODE": "disable",
    }


def ensure_cloud_proxy() -> dict:
    """Start (or reuse) a session-scoped cloud-sql-proxy. Returns the ``DB_*``
    env dict for connecting through it.

    Starts *this module's* proxy once, lazily, on an ephemeral port — a bare
    pytest process on the host has no compose ``cloudsql-proxy`` sidecar, so the
    suite launches its own (Section 4 of the dual-target design). Tear-down is
    the caller's job (the ``cloud_db`` pytest fixture terminates it); the module
    singleton here only guarantees we do not start N proxies for N callers.
    """
    if _proxy["port"] and _proxy["proc"] and _proxy["proc"].poll() is None:
        return _cloud_db_env()

    binary = _proxy_binary()
    if not binary:
        raise RuntimeError(
            "cloud-sql-proxy not found: expected scripts/cloud-sql-proxy or on PATH"
        )
    instance = cloud_sql_instance()
    if not instance or ":" not in instance:
        raise RuntimeError(f"cannot resolve Cloud SQL instance, got {instance!r}")

    # _free_port() closes its probe socket before cloud-sql-proxy binds the
    # same port — a real (if low-probability) TOCTOU race against anything
    # else on the host grabbing it first. One retry on a freshly-picked port
    # covers that without adding real complexity.
    last_exc: RuntimeError | None = None
    for _attempt in range(2):
        port = _free_port()
        proc = subprocess.Popen(
            [binary, instance, f"--port={port}", "--address=127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        _proxy["proc"] = proc
        _proxy["port"] = port

        deadline = time.time() + 30
        last_err = b""
        while time.time() < deadline:
            if _port_open(port):
                return _cloud_db_env()
            try:
                last_err, _ = proc.communicate(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        proc.terminate()
        last_exc = RuntimeError(
            f"cloud-sql-proxy failed to start on 127.0.0.1:{port} for {instance}: "
            f"{(last_err or b'').decode(errors='replace')[:300]}"
        )
    _proxy.update({"proc": None, "port": None})
    raise last_exc


def stop_cloud_proxy() -> None:
    """Terminate the proxy's whole process group, not just its direct PID.

    cloud-sql-proxy is launched with ``start_new_session=True`` so it (and
    any child it spawns) sits in its own process group — ``proc.terminate()``
    alone only reaches the direct PID. ``os.killpg`` reaches the group; fall
    back to ``proc.terminate()``/``proc.kill()`` if the group is already gone
    (e.g. the process already exited) or we lack permission to signal it.
    """
    proc = _proxy.get("proc")
    if proc and proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
    _proxy.update({"proc": None, "port": None})


# The cloud-sql-proxy only lives as long as its parent pytest process. A killed
# or errored session used to leave an orphaned proxy on its ephemeral port
# (a dozen accumulated during a long verification pass). Register module-level
# teardown at import time so the proxy dies with its process in every exit path.
import atexit as _atexit  # noqa: E402

_atexit.register(stop_cloud_proxy)


# ── db_env ────────────────────────────────────────────────────────────────────


def db_env(db: str = DEFAULT_DB_NAME, port: int | None = None) -> dict:
    """Env dict a suite needs to reach database ``db`` for the current target.

    local -> ``DB_*`` for 127.0.0.1:port (default ``LOCAL_TEST_DB_PORT`` because
             that is the only stack tests are allowed to write to).
    cloud -> starts/reuses the cloud-sql-proxy and returns ``DB_*`` for the
             ephemeral local port it listens on (read-only target).

    The ``db`` argument selects the database name via ``DB_NAME_<MODULE>``;
    ``db.connection`` maps module->database names itself, so callers should pass
    the module key (``om``/``ar``/``ap``/``office_manager``) they intend.
    """
    if is_cloud():
        env = ensure_cloud_proxy()
    else:
        valid = (LOCAL_DR_DB_PORT, LOCAL_TEST_DB_PORT)
        if port is not None and port not in valid:
            raise ValueError(
                f"refusing port {port}: tests must use {LOCAL_TEST_DB_PORT} "
                f"(write target) or {LOCAL_DR_DB_PORT} (read-only target)"
            )
        env = _local_db_env(port or LOCAL_TEST_DB_PORT)
    if db and db != DEFAULT_DB_NAME:
        env[f"DB_NAME_{db.upper().replace('-', '_')}"] = db
    return env


# ── Dashboard URL ─────────────────────────────────────────────────────────────

# Resolved once per target and cached for the session. cloud_auth.dashboard_url()
# shells out to gcloud (run services describe / IAP checks) and the WSL2
# cloud-sdk intermittently returns an empty result during token refresh — a
# transient failure that must not fail an entire suite (it surfaced mid-run in a
# 23-minute session as "Cannot resolve dashboard URL" in test_auth). Caching
# also removes the per-call gcloud describe the IAP path paid on every client.
_base_url_cache: dict = {}


def _resolve_cloud_base_url() -> str:
    from tests.cloud_auth import dashboard_url
    last: Exception | None = None
    for attempt in range(3):
        try:
            return dashboard_url()
        except (RuntimeError, FileNotFoundError, OSError) as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise (last if last is not None else RuntimeError("cannot resolve cloud dashboard URL"))


def dashboard_base_url() -> str:
    """Base URL of the dashboard for the current target.

    local -> http://127.0.0.1:5050 (the compose stack / bare dashboard).
    cloud -> delegate to ``tests.cloud_auth.dashboard_url()`` — reuse, do not
             reimplement the IAP-domain / run.app resolution. Resolved once per
             session and cached (transient gcloud-auth failures are retried).
    """
    key = current_target()
    if key in _base_url_cache:
        return _base_url_cache[key]
    if is_cloud():
        url = _resolve_cloud_base_url()
    else:
        url = os.environ.get("DASHBOARD_URL", "http://127.0.0.1:5050").rstrip("/")
    _base_url_cache[key] = url
    return url


# ── DashboardClient ───────────────────────────────────────────────────────────


class DashboardClient:
    """A small requests client that speaks to the dashboard for the current
    target. ``.get/.post/.delete`` return ``requests.Response`` so the shared
    checks in ``tests/dashboard_checks.py`` work identically for either target.

    Auth is injected per-call:
      local -> ``X-API-Key`` header
      cloud -> ``Authorization: Bearer <IAP identity token>``
    """

    def __init__(self, base_url: str, auth_header: dict | None = None):
        self.base_url = base_url.rstrip("/")
        self._auth_header = auth_header or {}
        self._timeout = 30
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        timeout = kwargs.pop("timeout", self._timeout)
        headers = dict(self._auth_header)
        headers.update(kwargs.pop("headers", {}) or {})
        return self.session.request(method, url, headers=headers, timeout=timeout, **kwargs)

    def get(self, path: str, **kwargs) -> requests.Response:
        return self._request("GET", path, **kwargs)

    def post(self, path: str, json=None, **kwargs) -> requests.Response:
        return self._request("POST", path, json=json, **kwargs)

    def delete(self, path: str, **kwargs) -> requests.Response:
        return self._request("DELETE", path, **kwargs)


_IAP_TOKEN_CACHE: dict = {}


def _cloud_auth_header() -> dict:
    """Bearer IAP token for cloud, transparently cached for the session."""
    token = _IAP_TOKEN_CACHE.get("token")
    if not token:
        from tests.cloud_auth import identity_token
        token = identity_token()
        if not token:
            raise RuntimeError("cloud IAP identity token resolution returned empty")
        _IAP_TOKEN_CACHE["token"] = token
    return {"Authorization": f"Bearer {token}"}


def _api_key_value() -> str:
    return os.environ.get("SIPP_API_KEY", "test-api-key-local")


@functools.lru_cache(maxsize=1)
def api_client() -> DashboardClient:
    """A cached ``DashboardClient`` for the current target (one per session,
    like the equivalent fixture in ``tests/test_cloud_deploy.py``).
    """
    if is_cloud():
        return DashboardClient(dashboard_base_url(), _cloud_auth_header())
    return DashboardClient(dashboard_base_url(), {"X-API-Key": _api_key_value()})


# ── Writes gate ───────────────────────────────────────────────────────────────


def allow_cloud_writes() -> bool:
    """Whether this run was also passed ``--allow-cloud-writes``.

    Requires BOTH the env var AND the documented flag — never either alone.
    This is the safety valve that keeps bucket-C suites out of production
    unless a human has explicitly opted in (docs/internal/CLINE_PROMPT_DUAL_TARGET_TESTS.md §6).
    """
    from tests.conftest import _allow_cloud_writes_flag
    return _allow_cloud_writes_flag()


def assert_writes_allowed(reason: str) -> None:
    """Bucket-C gate: no-op under local, ``pytest.skip`` under cloud unless the
    process was also invoked with ``--allow-cloud-writes``.

    Call this at the TOP of any test (or in conftest/skipif) that would write
    to the target database. Under cloud with the flag the caller still must be
    a table a human pre-approved in ``tests/TARGET_MATRIX.md``; this gate is the
    hard floor, not the whole story.
    """
    if not is_cloud():
        return
    if not allow_cloud_writes():
        import pytest
        raise pytest.skip(
            f"cloud target refuses writes without --allow-cloud-writes: {reason}"
        )


def allow_cloud_browser() -> bool:
    """Whether this run was also passed ``--allow-cloud-browser``.

    Mirrors ``allow_cloud_writes()`` for a different axis: ``tests/e2e``
    doesn't write to the database, but it drives a real browser against the
    production dashboard through IAP, which deserves the same
    "opt in explicitly" default-to-not treatment. Without this gate, a bare
    ``SIPP_TEST_TARGET=cloud pytest tests/ -q`` silently swept ``tests/e2e``
    into the run (its ``conftest.py`` already resolves the cloud dashboard URL
    unconditionally) — found in the PR #143 review, not hypothetical.
    """
    from tests.conftest import _allow_cloud_browser_flag
    return _allow_cloud_browser_flag()


def assert_cloud_browser_allowed(reason: str) -> None:
    """Browser-automation gate: no-op under local, ``pytest.skip`` under cloud
    unless the process was also invoked with ``--allow-cloud-browser``.

    Call this from an autouse fixture in any suite that drives a browser
    against the target dashboard (currently just ``tests/e2e``).
    """
    if not is_cloud():
        return
    if not allow_cloud_browser():
        import pytest
        raise pytest.skip(
            f"cloud target refuses browser automation without --allow-cloud-browser: {reason}"
        )


def financial_writes_local_only(reason: str):
    """Bucket-D gate (Section 6): a suite that writes a financially load-bearing
    table is local-only *permanently* — it must never run against cloud even with
    ``--allow-cloud-writes``. Returns a ``pytest.mark.skipif`` for use as
    module-level ``pytestmark``. ``reason`` names the table/impact.
    """
    import pytest
    return pytest.mark.skipif(
        current_target() == "cloud",
        reason=(
            f"writes to a production financial table — local-only by design: "
            f"{reason} (docs/internal/CLINE_PROMPT_DUAL_TARGET_TESTS.md §6)"
        ),
    )