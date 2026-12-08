"""
Shared fixtures and path map for Google Drive storage tests.

Provider-relative paths are relative to the "Your Company" My Drive folder.

To run GDrive tests, authenticate first:
  gcloud auth application-default login \
    --scopes=https://www.googleapis.com/auth/drive.readonly
Then share the "Your Company" My Drive folder with the service account email.
"""
from __future__ import annotations
import os
from pathlib import Path
import pytest

# Values that mean "no usable Gemini key" — a real call with any of these fails
# with 400 API_KEY_INVALID, so LLM-dependent tests must skip rather than run.
PLACEHOLDER_GEMINI_KEYS = frozenset({
    "", "test", "test-key", "test-key-for-unit-tests", "dummy", "CHANGE_ME",
})
_PLACEHOLDER_KEYS = PLACEHOLDER_GEMINI_KEYS

# Load local test environment (Docker Postgres on 15433) before any DB imports.
# This overrides .env Cloud SQL proxy settings for bare pytest runs.
#
# DUAL-TARGET: this must be target-aware. `.env.local.test` pins DB_HOST/DB_PORT
# to the LOCAL stacks, and `override=True` means it wins over anything already in
# the environment — including a deliberately-exported `DB_HOST` pointing at a
# Cloud SQL proxy for `SIPP_TEST_TARGET=cloud`. So we only load it when the
# target is local; under cloud, tests/target.py owns env resolution and this
# load must NOT clobber it. The default (no env var) stays local, identically.
try:
    import os as _os
    from dotenv import dotenv_values, load_dotenv
    _ROOT = Path(__file__).parent.parent
    from tests.target import current_target as _current_target
    if _current_target() == "local":
        load_dotenv(str(_ROOT / ".env.local.test"), override=True)

    # .env.local.test ships a placeholder GEMINI_API_KEY so mocked tests never
    # spend credits, but it must not mask a real key — the LLM-dependent tests
    # skip on a placeholder and 400 on a bogus one. Promote the real key from
    # .env.local when it exists. This applies to BOTH targets: under cloud we do
    # NOT load .env.local.test, so GEMINI_API_KEY is whatever the invoking
    # session exported; if it is absent/placeholder, real-LLM tests would 400 —
    # promote the real key the same way as local.
    if _os.environ.get("GEMINI_API_KEY", "") in _PLACEHOLDER_KEYS:
        _real = (dotenv_values(str(_ROOT / ".env.local")) or {}).get("GEMINI_API_KEY", "")
        if _real and _real not in _PLACEHOLDER_KEYS:
            _os.environ["GEMINI_API_KEY"] = _real
except ImportError:
    pass

# ── Google Drive base folder name (in My Drive) ───────────────────────────────
# Resolved from tenant.json, NOT hardcoded. It was pinned to the sanitized
# placeholder "Your Company" while the real folder is whatever the tenant
# configured, so the gdrive fixture never found it and skipped all 26 Drive
# tests — silently, on every suite run since the open-source scrub. A skip reads
# as "environment not available"; these were "test looking for the wrong name".
def _gdrive_base_folder() -> str:
    try:
        from core.config_loader import get_config
        name = (get_config("tenant") or {}).get("gdrive_base_folder")
        if name and "CHANGE_ME" not in str(name):
            return str(name)
    except Exception:
        pass
    return "Your Company"   # sanitized template default


GDRIVE_BASE_FOLDER = _gdrive_base_folder()

# ── All agent folder paths (provider-relative, forward slashes) ───────────────
# These are relative to GDRIVE_BASE_FOLDER in My Drive.
AGENT_PATHS: dict[str, str] = {
    # ── O&M Manager ────────────────────────────────────────────────────────────
    "om_invoice_scan_base": "Invoices",

    # ── AP Checker ─────────────────────────────────────────────────────────────
    "ap_invoices_root": "Invoices",
    "ap_inbox":         "Invoices/Inbox",

    # ── AR Checker — PPA Billing (one per LLC) ─────────────────────────────────
    "ar_ppa_entity1":     "Project Construction and Operations/Entity 1 LLC/PPA Billing",
    "ar_ppa_pinehollow":   "Project Construction and Operations/Entity 5 LLC/PPA Billing",
    "ar_ppa_bpct":       "Project Construction and Operations/Entity 6 LLC/PPA Billing",
    "ar_ppa_pr1":        "Project Construction and Operations/Entity 8 LLC/PPA Billing",
    "ar_ppa_crestline": "Project Construction and Operations/Entity 7 LLC/PPA Billing",
    "ar_ppa_entity3":    "Project Construction and Operations/Entity 3 LLC/PPA Billing",
    "ar_ppa_entity2":    "Project Construction and Operations/Entity 2 LLC/PPA Billing",
    "ar_ppa_lakesidesd":   "Project Construction and Operations/Entity 4 LLC/PPA Billing",

    # ── AR Checker — Bank Statements (one per LLC / account) ───────────────────
    "ar_bank_entity1_op":     "Financial Statements/Bank Statements/F&M - Entity1/Bank Statements - x1222 - Operating Account",
    "ar_bank_entity1_ctrl":   "Financial Statements/Bank Statements/F&M - Entity1/Bank Statements - x1333 - Bank Control Account",
    "ar_bank_pinehollow_op":   "Financial Statements/Bank Statements/F&M - Entity5/Checking - x3250 - Operating Account",
    "ar_bank_pinehollow_ctrl": "Financial Statements/Bank Statements/F&M - Entity5/Checking - x1555 - Bank Control Account",
    "ar_bank_bpct":          "Financial Statements/Bank Statements/Sunwest - BPCT/Checking x0001",
    "ar_bank_entity3":       "Financial Statements/Bank Statements/Sunwest - Entity3/Checking Acct - x3285 - Operating Account",
    "ar_bank_entity3_escrow": "Financial Statements/Bank Statements/Sunwest - Entity3/Escrow Account - x3376",
    "ar_bank_pr1":           "Financial Statements/Bank Statements/BlueVine - EX1 Solar/Checking 0002",
    "ar_bank_prud_op":       "Financial Statements/Bank Statements/F&M - Crestline/Checking - x0003 - Operating Account",
    "ar_bank_prud_ctrl":     "Financial Statements/Bank Statements/F&M - Crestline/Checking - x0004 - Bank Control Account",
    "ar_bank_united_op":     "Financial Statements/Bank Statements/Sunwest - Lakeside/Checking 0005",
    "ar_bank_united_inc":    "Financial Statements/Bank Statements/Sunwest - Lakeside/Checking 0006 (incentives)",
    "ar_bank_entity2":       "Financial Statements/Bank Statements/F&M - Entity2/Checking x1111",
}


# ── GDrive helper (lazy-loaded so tests don't import google libs eagerly) ─────

def _build_drive_service():
    from googleapiclient.discovery import build

    # Prefer domain-wide delegation when the tenant uses it — a plain SA sees
    # only its own (empty) Drive, so these tests would find nothing and the
    # failure would look like missing data rather than wrong credentials.
    from core.google_delegation import delegated_credentials, is_drive_delegation_enabled
    if is_drive_delegation_enabled():
        creds = delegated_credentials(["https://www.googleapis.com/auth/drive"], "drive")
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    # Otherwise: SA key (setup/auth-gdrive.py) over ADC
    token_file = Path(__file__).parent.parent / "credentials" / "sipp-runner-key.json"

    if token_file.exists():
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_file(
            str(token_file),
            scopes=["https://www.googleapis.com/auth/drive.readonly"],
        )
    else:
        import google.auth
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])

    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _find_folder(service, name: str, parent_id: str | None = None) -> str | None:
    """Return the Drive file ID for a folder with the given name, or None."""
    q = f"name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    if parent_id:
        q += f" and '{parent_id}' in parents"
    resp = service.files().list(q=q, fields="files(id,name)", pageSize=5).execute()
    files = resp.get("files", [])
    return files[0]["id"] if files else None


def _resolve_path(service, base_id: str, rel_path: str) -> str | None:
    """Walk rel_path parts from base_id, returning the final folder ID or None."""
    current = base_id
    for part in rel_path.split("/"):
        current = _find_folder(service, part, parent_id=current)
        if current is None:
            return None
    return current


def _list_children(service, folder_id: str) -> list[str]:
    """List names of all direct children (files + folders) in a Drive folder."""
    results, page_token = [], None
    while True:
        resp = service.files().list(
            q=f"'{folder_id}' in parents and trashed=false",
            fields="nextPageToken,files(name)",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        results.extend(f["name"] for f in resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return results


@pytest.fixture(scope="session")
def gdrive():
    """Session-scoped GDrive service + base folder ID. Skips if ADC not configured."""
    try:
        svc = _build_drive_service()
        base_id = _find_folder(svc, GDRIVE_BASE_FOLDER)
        if not base_id:
            pytest.skip(f"Google Drive folder '{GDRIVE_BASE_FOLDER}' not found or not shared with this account.")
        return {"service": svc, "base_id": base_id}
    except Exception as e:
        pytest.skip(f"Google Drive authentication failed: {e}")


@pytest.fixture(scope="session")
def agent_paths() -> dict[str, str]:
    return AGENT_PATHS


# ── Plaid live test flag ──────────────────────────────────────────

def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", default=False,
                     help="Run live Plaid API connectivity tests")
    parser.addoption("--model", action="store", default=None,
                     help="Override orchestrator model for routing eval "
                          "(e.g. gemini-2.5-flash, gemini-2.5-pro)")
    # DUAL-TARGET (Section 2/6): the bucket-C safety valve. Cloud-target writes
    # require BOTH SIPP_TEST_TARGET=cloud AND this explicit flag — never either
    # alone. Without it, assert_writes_allowed() skips under cloud.
    parser.addoption("--allow-cloud-writes", action="store_true", default=False,
                     help="Permit bucket-C suites to write under "
                          "SIPP_TEST_TARGET=cloud (requires human per-table "
                          "sign-off in tests/TARGET_MATRIX.md)")
    # DUAL-TARGET safety valve for tests/e2e: cloud-target Playwright drives a
    # real browser against the production dashboard through IAP. Without this,
    # a bare `SIPP_TEST_TARGET=cloud pytest tests/ -q` would silently sweep
    # tests/e2e into the run — same "default to not" principle as
    # --allow-cloud-writes, for a different axis (browser automation, not DB
    # writes).
    parser.addoption("--allow-cloud-browser", action="store_true", default=False,
                     help="Permit tests/e2e Playwright suites to run against "
                          "SIPP_TEST_TARGET=cloud")
    # Live-progress file: append one line per terminal test outcome as it fires,
    # so a watcher (agent / tail -f / another terminal) can monitor a run with a
    # single cheap file read — the closest thing to a callback in a
    # request/response tool model. Empty (default) = feature off.
    parser.addoption("--progress-file", action="store", default=None, metavar="PATH",
                     help="Append per-test PASSED/FAILED/SKIPPED/ERROR lines to PATH "
                          "(plain text; tail -f it for live progress)")


# Session-global mirror of --allow-cloud-writes, set once in pytest_configure so
# tests.target.allow_cloud_writes() can read it out of band (it has no request
# handle). The default stays False — the flag existing is not approval.
_ALLOW_CLOUD_WRITES: bool = False
_ALLOW_CLOUD_BROWSER: bool = False


def pytest_configure(config):
    """Session-config once: record --allow-cloud-writes/--allow-cloud-browser
    AND open the optional --progress-file (one configure hook, not two)."""
    global _ALLOW_CLOUD_WRITES
    _ALLOW_CLOUD_WRITES = bool(config.getoption("--allow-cloud-writes", default=False))
    global _ALLOW_CLOUD_BROWSER
    _ALLOW_CLOUD_BROWSER = bool(config.getoption("--allow-cloud-browser", default=False))
    global _PROGRESS_FH
    path = config.getoption("--progress-file", default=None)
    if path:
        try:
            fh = open(path, "w", encoding="utf-8")
            fh.write(_progress_header() + "\n")
            fh.flush()
            _PROGRESS_FH = fh
        except OSError as exc:
            print(f"[progress] cannot open {path}: {exc} — progress disabled")


def _allow_cloud_writes_flag() -> bool:
    """Whether this pytest run passed ``--allow-cloud-writes``."""
    return _ALLOW_CLOUD_WRITES


def _allow_cloud_browser_flag() -> bool:
    """Whether this pytest run passed ``--allow-cloud-browser``."""
    return _ALLOW_CLOUD_BROWSER


# ── Live progress file (--progress-file) ──────────────────────────────────────
# One plain-text line per TERMINAL test outcome, flushed immediately, so a
# watcher reads a tiny file instead of re-tailing the (fast-growing) run log.
# Terminal = the final phase of each test: PASSED on "call" pass,
# FAILED/ERROR on the corresponding failure, SKIPPED at setup. Intermediate
# setup/teardown reports of otherwise-passing tests are suppressed.
_PROGRESS_FH = None


def _progress_write(line: str) -> None:
    if _PROGRESS_FH is None:
        return
    try:
        _PROGRESS_FH.write(line + "\n")
        _PROGRESS_FH.flush()
    except Exception:
        pass  # never let the progress file break the run


def _progress_header() -> str:
    try:
        from tests.target import current_target
        tgt = current_target()
    except Exception:
        tgt = "unknown"
    return f"# session target={tgt}"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Classify by (report.when, report.outcome) directly.

    Bug fixed 2026-08-22: pytest's ``TestReport.outcome`` is only ever
    "passed"/"failed"/"skipped" — there is no literal "error" value. What the
    terminal summary calls an "error" is a "failed" report where
    ``when != "call"`` (a setup/teardown failure). The previous version here
    filtered out every non-"call" report except skips
    (``if report.when != "call" and report.outcome != "skipped": return``),
    which silently dropped every setup/teardown failure — a live 74-minute
    cloud stress run reported ``errors=0`` in its own summary line while the
    real pytest run had 7 (all `test_dashboard_ui.py` setup failures), and its
    unreachable ``else: # error`` branch never once fired. Branching on the
    actual (when, outcome) pair instead means every terminal report is
    classified into exactly one bucket, matching what pytest's own "=N passed,
    M failed, ... =" line counts.
    """
    outcome = yield
    report = outcome.get_result()
    if report.outcome == "passed" and report.when == "call":
        _progress_write(f"PASSED {report.nodeid}")
    elif report.outcome == "skipped" and report.when in ("setup", "call"):
        _progress_write(f"SKIPPED {report.nodeid}")
    elif report.outcome == "failed":
        if report.when == "call":
            _progress_write(f"FAILED {report.nodeid}")
        else:
            _progress_write(f"ERROR {report.nodeid}")


def pytest_sessionfinish(session, exitstatus):
    """Write the single-line summary so `tail -1` is the verdict.

    Bug fixed 2026-08-22: this used to trust the incremental `_PROGRESS_COUNTS`
    tally, which only sees test *items* going through
    `pytest_runtest_makereport` — a collection-time skip/error (e.g. a module
    that fails to import) never reaches that hook at all, so the tally could
    still under/over-count even after the classification fix above. Reading
    pytest's own terminal-reporter `.stats` instead guarantees this line
    always agrees with the real "=N passed, M failed, ... =" summary, because
    it IS the same data that line is built from.
    """
    if _PROGRESS_FH is None:
        return
    try:
        terminalreporter = session.config.pluginmanager.get_plugin("terminalreporter")
        stats = getattr(terminalreporter, "stats", {}) or {}
        passed = len(stats.get("passed", []))
        failed = len(stats.get("failed", []))
        skipped = len(stats.get("skipped", []))
        errors = len(stats.get("error", []))
        _progress_write(
            f"# summary passed={passed} failed={failed} "
            f"skipped={skipped} errors={errors} exit={exitstatus}"
        )
    finally:
        try:
            _PROGRESS_FH.close()
        except Exception:
            pass


@pytest.fixture(scope="session")
def live(request):
    return request.config.getoption("--live")


# ── Cloud database access for a bare host pytest run ──────────────────────────
# DUAL-TARGET (Section 4): a bare pytest process has no compose `cloudsql-proxy`
# sidecar, so a suite that needs the cloud database under `SIPP_TEST_TARGET=cloud`
# asks for this session fixture. It starts target.py's own proxy lazily, exports
# the DB_* env vars db.connection reads, and tears the proxy down at session end.
# Under local *or* when the prerequisites are missing it skips with a named
# reason (reachability behind capabilities.py's rule — never a hard failure).
@pytest.fixture(scope="session")
def cloud_db_env():
    """DB_* env dict for the current target's database, proxy ensured.

    local -> 127.0.0.1:<test-port>, no subprocess launched.
    cloud -> launches/reuses a cloud-sql-proxy and returns its ephemeral port.
    Skips (does not fail) when the cloud prerequisites are genuinely absent,
    naming exactly what is missing.
    """
    from tests import target
    if not target.is_cloud():
        yield target.db_env()
        return

    from tests.capabilities import cloud_sql_proxy_reason as _proxy_reason
    reason = _proxy_reason()
    if reason:
        pytest.skip(reason)

    try:
        env = target.ensure_cloud_proxy()
    except (RuntimeError, OSError) as exc:
        pytest.skip(f"cloud-sql-proxy failed to start for stack acme: {exc}")
    saved = {k: os.environ.get(k) for k in tuple(os.environ) if k.startswith("DB_")}
    os.environ.update({k: v for k, v in env.items() if v is not None})
    try:
        yield env
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        target.stop_cloud_proxy()


# Credential variables that PRODUCT code exports into os.environ as a side
# effect (gcloud delegation in deploy.py / tests/cloud_auth.py /
# scripts/cloud-sql-proxy.py, the WSL OAuth flow in core/google_oauth.py).
# A test that drives one of those paths must not leave the value behind for
# every later test — and `monkeypatch.delenv(k, raising=False)` on an ABSENT
# key records no undo, so tests that "cleaned" the variable first still leaked
# what the code then set (measured 2026-11-30: four files). Registering each
# key here makes teardown restore its exact pre-test state.
_EXPORTED_CREDENTIAL_VARS = (
    "CLOUDSDK_AUTH_ACCESS_TOKEN",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "OAUTHLIB_INSECURE_TRANSPORT",
)


@pytest.fixture(autouse=True)
def _undo_exported_credential_vars(monkeypatch):
    for key in _EXPORTED_CREDENTIAL_VARS:
        if key in os.environ:
            monkeypatch.setenv(key, os.environ[key])   # records the original
        else:
            monkeypatch.setenv(key, "")
            monkeypatch.delenv(key)                    # records "absent"
    yield


# ── Outbound mail delivery (core/outbound_mail.py, 2026-12-08) ──────────────
# A tenant's config/local decides whether vendor/offtaker mail is SENT or
# DRAFTED. Unit tests assert the code's behaviour, not the tenant's choice, so
# every test starts from the sanitized template (all flows "draft", no
# From override, no signature). A test about sending asks for it explicitly:
#
#     def test_x(outbound):
#         outbound(delivery={"om_vendor": "send"}, signature="Ops Team")

@pytest.fixture(autouse=True)
def _outbound_template(monkeypatch):
    import core.outbound_mail as om
    monkeypatch.setattr(om, "_profile", lambda: {})


@pytest.fixture
def outbound(monkeypatch):
    import core.outbound_mail as om

    def _set(**cfg):
        monkeypatch.setattr(om, "_profile", lambda: {"outbound_email": dict(cfg)})
    return _set
