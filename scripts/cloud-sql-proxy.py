#!/usr/bin/env python3
"""
cloud-sql-proxy.py -- Cloud SQL Proxy lifecycle manager + SQL runner.

Primary interface for running SQL against Cloud SQL PostgreSQL.
Manages the cloud-sql-proxy process, validates GCP credentials,
and provides query/DDL execution with pretty-printed output.

Usage:
    python scripts/cloud-sql-proxy.py start              # Start proxy (validates ADC first)
    python scripts/cloud-sql-proxy.py stop               # Stop proxy
    python scripts/cloud-sql-proxy.py restart            # Restart proxy
    python scripts/cloud-sql-proxy.py status             # Full status: ADC + proxy + DB
    python scripts/cloud-sql-proxy.py login              # Refresh GCP credentials (opens browser)
    python scripts/cloud-sql-proxy.py ensure             # Start silently if not running
    python scripts/cloud-sql-proxy.py query "SELECT ..." [--db om|ar|ap|office_manager]
    python scripts/cloud-sql-proxy.py alter "UPDATE ..." [--db ap]

DB shorthand names:
    om             -> om_db
    ar             -> ar_db
    ap             -> ap_db
    office_manager -> office_manager_db

Password resolution order:
    1. DB_PASSWORD environment variable (local dev / .env file)
    2. GCP Secret Manager secret "db-password" (requires valid ADC)
"""

import argparse
import os
import platform
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.config_loader import tenant_project_id  # noqa: E402

# -- Configuration --------------------------------------------------------------

PROJECT_ID  = os.environ.get("PROJECT_ID") or tenant_project_id()
REGION      = os.environ.get("REGION",      "us-central1")
DB_INSTANCE = os.environ.get("DB_INSTANCE", "sipp-db")
DB_USER     = os.environ.get("DB_USER",     "sipp_app")
# The proxy's OWN port — never DB_PORT, which names whatever database the
# caller's shell points at (an inherited DB_PORT=15433 would have started the
# proxy on the local DR copy's port), and never Postgres's default 5432, so
# nothing reaches production by defaulting to it. db.connection owns it.
from db.connection import cloud_sql_proxy_port  # noqa: E402
DB_PORT     = cloud_sql_proxy_port()

# Short name -> actual Postgres DB name
DB_NAMES = {
    "om":             "om_db",
    "ar":             "ar_db",
    "ap":             "ap_db",
    "office_manager": "office_manager_db",
    # Pass-through for full names
    "om_db":             "om_db",
    "ar_db":             "ar_db",
    "ap_db":             "ap_db",
    "office_manager_db": "office_manager_db",
}
DEFAULT_DB = "om_db"

# Cloud SQL connection name can be overridden or is constructed automatically
INSTANCE_CONNECTION_NAME = os.environ.get(
    "CLOUD_SQL_INSTANCE",
    f"{PROJECT_ID}:{REGION}:{DB_INSTANCE}",
)

SCRIPT_DIR = Path(__file__).parent.resolve()
PROXY_BIN  = SCRIPT_DIR / "cloud-sql-proxy"
PID_FILE   = SCRIPT_DIR / ".cloud-sql-proxy.pid"

# -- Subprocess helpers ---------------------------------------------------------

def _run(cmd, check=True, capture=True, **kw):
    """Run a subprocess, return CompletedProcess."""
    if isinstance(cmd, str):
        cmd = cmd.split()
    kw_full = dict(capture_output=True, text=True, **kw) if capture else {}
    r = subprocess.run(cmd, check=False, **kw_full)
    if check and r.returncode != 0:
        hint = r.stderr.strip() if capture and r.stderr else ""
        raise RuntimeError(f"Command failed (rc={r.returncode}): {' '.join(cmd)}\n{hint}")
    return r

# -- Service-account key (no personal reauth) ---------------------------------
#
# The operator's ADC sits under the Workspace reauth policy and expires on a
# schedule; when it does, `start`/`status`/`query` all refused with "token
# expired -- needs re-authentication" although the key the proxy actually needs
# was on disk the whole time (2026-10-20: the proxy had been down since the
# 10-19 expiry). Same rule as deploy.py's deployer key (docs/internal/DECISIONS.md,
# 2026-10-19): prefer a service-account key, here the RUNNER key — the identity
# the compose cloudsql-proxy sidecar already uses, holding cloudsql.client and
# secretmanager.secretAccessor (for db-password).
#
#   SIPP_PROXY_KEY_FILE set and non-empty → that path (relative to repo root)
#   SIPP_PROXY_KEY_FILE set to ""         → opt out; personal ADC
#   unset                                 → credentials/sipp-runner-key.json
#
# `login` never uses the key: it exists to refresh the personal credential.
PROXY_KEY_ENV = "SIPP_PROXY_KEY_FILE"
DEFAULT_PROXY_KEY = "credentials/sipp-runner-key.json"


def _service_account_key_path() -> Path | None:
    raw = os.environ.get(PROXY_KEY_ENV)
    if raw is not None and not raw.strip():
        return None
    explicit = raw is not None
    p = Path(raw.strip() if explicit else DEFAULT_PROXY_KEY).expanduser()
    if not p.is_absolute():
        p = SCRIPT_DIR.parent / p
    if not p.is_file():
        if explicit:
            print(f"  WARN: {PROXY_KEY_ENV}={raw} does not exist -- using personal ADC.",
                  file=sys.stderr)
        return None
    try:
        import json as _json
        kind = _json.loads(p.read_text()).get("type")
    except Exception:
        kind = None
    if kind != "service_account":
        print(f"  WARN: {p} is not a service-account key (type={kind!r}) -- using personal ADC.",
              file=sys.stderr)
        return None
    return p


def _prefer_service_account_key(command: str | None) -> Path | None:
    """Point gcloud, the proxy binary and google-auth at the SA key, if any.

    Returns the key used, or None (personal ADC). An operator export of
    GOOGLE_APPLICATION_CREDENTIALS / CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE is
    left alone — an explicit choice must never be silently replaced.
    """
    if command == "login":
        return None
    if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or \
            os.environ.get("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"):
        return None
    key = _service_account_key_path()
    if key is None:
        return None
    os.environ["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] = str(key)
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(key)
    # A cached personal token would otherwise shadow the key for gcloud.
    os.environ.pop("CLOUDSDK_AUTH_ACCESS_TOKEN", None)
    return key


# -- GCP credential helpers -----------------------------------------------------

def _check_adc() -> tuple[bool, str]:
    """
    Check whether Application Default Credentials are valid.
    Returns (is_valid, human_readable_reason).
    """
    r = _run(
        ["gcloud", "auth", "application-default", "print-access-token"],
        check=False,
    )
    if r.returncode == 0 and r.stdout.strip():
        return True, "valid"

    err = (r.stderr or "").strip()
    if "Reauthentication" in err or "reauthentication" in err:
        return False, "token expired -- needs re-authentication"
    if "Could not automatically determine credentials" in err:
        return False, "no credentials found -- never logged in"
    return False, err or "unknown error"

def _require_adc():
    """
    Assert ADC is valid.  If not, print a clear fix message and exit.
    Call this before any operation that needs GCP (proxy start, Secret Manager).
    """
    valid, reason = _check_adc()
    if not valid:
        print()
        print("  FAIL GCP Application Default Credentials are invalid.")
        print(f"    Reason: {reason}")
        print()
        print("  Fix -- put the runner service-account key at")
        print(f"      {DEFAULT_PROXY_KEY}   (or set {PROXY_KEY_ENV}=<path>)")
        print("  or refresh the personal credential (WSL2: copy-paste the URL manually):")
        print()
        print("      python3 scripts/wsl2-gcloud-auth.py")
        print()
        print("  Then retry:  python3 scripts/cloud-sql-proxy.py start")
        print()
        sys.exit(1)

def _get_password() -> str:
    """
    Resolve the DB password.

    Order:
      1. DB_PASSWORD env var  (set in .env for local dev)
      2. GCP Secret Manager   (requires valid ADC)
    """
    # NOTE: this DB password ends in a carriage return ('\r') that is genuinely
    # part of the secret. Two traps follow from that:
    #   1. Never .strip()/.rstrip('\r') the value — that drops the real '\r'
    #      (25 chars -> 24) and causes "password authentication failed".
    #   2. The secret must be read as raw BYTES. subprocess text=True applies
    #      universal-newline translation ('\r\n' -> '\n'), which silently
    #      destroys the '\r' before we ever see it. So we capture bytes here and
    #      strip only the single trailing '\n' line terminator.
    pw = os.environ.get("DB_PASSWORD", "")
    if pw.strip():
        return pw.rstrip("\n")

    # Secret Manager path — use Python client (ADC), not gcloud CLI.
    # gcloud CLI requires an interactive user-login refresh; ADC does not.
    try:
        from google.cloud import secretmanager as _sm
        client = _sm.SecretManagerServiceClient()
        name   = f"projects/{PROJECT_ID}/secrets/db-password/versions/latest"
        resp   = client.access_secret_version(request={"name": name})
        # Strip only trailing newline — preserve any embedded \r (see note above).
        pw = resp.payload.data.decode("utf-8").rstrip("\n")
        if not pw:
            raise RuntimeError("Secret Manager returned an empty db-password.")
        return pw
    except Exception as exc:
        raise RuntimeError(
            f"Cannot get DB password from Secret Manager: {exc}\n"
            "  Set DB_PASSWORD in your environment or run:\n"
            "      python3 scripts/wsl2-gcloud-auth.py"
        ) from exc

# -- Port / process helpers -----------------------------------------------------

def _is_port_listening(port=DB_PORT) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0

def _read_pid() -> int | None:
    if PID_FILE.exists():
        try:
            return int(PID_FILE.read_text().strip())
        except (ValueError, OSError):
            return None
    return None

def _is_process_running(pid) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False

def _kill_pid(pid: int):
    """Kill a process by PID."""
    try:
        os.kill(pid, signal.SIGTERM)
    except Exception as e:
        print(f"  Warning: could not kill PID {pid}: {e}")

def _find_port_pid(port: int) -> int | None:
    """Find the PID listening on a given port (ss, falling back to lsof)."""
    r = _run(["ss", "-tlnp", f"sport = :{port}"], check=False)
    if r.returncode == 0:
        import re as _re
        m = _re.search(r"pid=(\d+)", r.stdout)
        if m:
            return int(m.group(1))
    r = _run(["lsof", "-ti", f":{port}"], check=False)
    if r.returncode == 0 and r.stdout.strip():
        try:
            return int(r.stdout.strip().splitlines()[0])
        except (ValueError, IndexError):
            pass
    return None

def _kill_port_processes(port: int) -> bool:
    """Kill all processes listening on the given port.  Returns True if anything was killed."""
    killed = False
    pid = _find_port_pid(port)
    while pid:
        print(f"  Killing PID {pid} (listening on port {port}) ...")
        _kill_pid(pid)
        time.sleep(0.3)
        new_pid = _find_port_pid(port)
        killed = True
        if new_pid == pid:
            break  # kill didn't work — avoid infinite loop
        pid = new_pid
    return killed

# -- DB connection helpers ------------------------------------------------------

def _resolve_db(name: str | None) -> str:
    """Resolve short DB name to full Postgres DB name."""
    if not name:
        return DEFAULT_DB
    resolved = DB_NAMES.get(name.lower())
    if not resolved:
        raise ValueError(
            f"Unknown database '{name}'. "
            f"Valid names: {', '.join(sorted(set(DB_NAMES.values())))}"
        )
    return resolved

def _connect(password: str, db_name: str):
    """Open a psycopg2 connection. Returns conn."""
    import psycopg2
    return psycopg2.connect(
        host="127.0.0.1", port=DB_PORT,
        user=DB_USER, password=password, dbname=db_name,
        connect_timeout=10, sslmode="disable",
    )

def _test_connection(password: str, db_name: str = None, quiet: bool = False) -> bool:
    """Test Postgres connectivity. Returns True on success."""
    db = db_name or DEFAULT_DB
    try:
        conn = _connect(password, db)
        conn.cursor().execute("SELECT 1")
        conn.close()
        if not quiet:
            print(f"  OK DB connection OK  (db={db}, user={DB_USER})")
        return True
    except Exception as e:
        if not quiet:
            print(f"  FAIL DB connection failed  (db={db}): {e}")
        return False

# -- Proxy lifecycle ------------------------------------------------------------

# cloud-sql-proxy v2 release to fetch when the binary is missing. v2 uses a
# different CLI than v1 (positional instance + --port), which _start_proxy relies on.
PROXY_VERSION = "v2.15.2"

def _ensure_proxy_binary():
    """Download the cloud-sql-proxy v2 binary if not present."""
    if PROXY_BIN.exists():
        return
    print(f"  Downloading cloud-sql-proxy {PROXY_VERSION} to {PROXY_BIN} ...")
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    system = "darwin" if platform.system().lower() == "darwin" else "linux"
    base = f"https://storage.googleapis.com/cloud-sql-connectors/cloud-sql-proxy/{PROXY_VERSION}"
    asset = f"cloud-sql-proxy.{system}.{arch}"
    urllib.request.urlretrieve(f"{base}/{asset}", str(PROXY_BIN))
    os.chmod(str(PROXY_BIN), 0o755)
    print("  OK Downloaded cloud-sql-proxy")

def start_proxy(silent: bool = False) -> bool:
    """
    Start cloud-sql-proxy.

    1. Validates ADC (aborts with clear message if expired).
    2. If proxy is already running AND connections work -> reuse it.
    3. If proxy is running but connections fail (stale auth) -> kill and restart.
    4. Returns True when proxy is up and DB connection verified.
    """
    # 1. Check ADC first -- proxy cannot forward without valid GCP credentials
    _require_adc()
    password = _get_password()

    # 2. Check if a working proxy is already running
    pid = _read_pid()
    if _is_port_listening(DB_PORT):
        if _test_connection(password, quiet=True):
            if not silent:
                print(f"  OK Proxy already running and connected  (port {DB_PORT})")
            return True
        # Port is listening but connections fail -> stale proxy, kill it
        if not silent:
            print(f"  WARNING: Port {DB_PORT} is in use but DB connections fail (stale proxy) -- restarting ...")
        stale_pid = pid or _find_port_pid(DB_PORT)
        if stale_pid:
            _kill_pid(stale_pid)
        else:
            # Windows: find by port
            found_pid = _find_port_pid(DB_PORT)
            if found_pid:
                _kill_pid(found_pid)
        PID_FILE.unlink(missing_ok=True)
        # Wait for port to free
        for _ in range(10):
            if not _is_port_listening(DB_PORT):
                break
            time.sleep(0.5)

    # 3. Start a fresh proxy
    PID_FILE.unlink(missing_ok=True)
    _ensure_proxy_binary()

    if not silent:
        print("  Starting cloud-sql-proxy ...")
        print(f"    Instance : {INSTANCE_CONNECTION_NAME}")
        print(f"    Port     : {DB_PORT}")

    # cloud-sql-proxy v2 syntax: instance is positional, port/address are flags.
    # (v1 used "-instances=NAME=tcp:PORT" — removed; the bundled binary is v2.x.)
    cmd = [str(PROXY_BIN), INSTANCE_CONNECTION_NAME,
           f"--port={DB_PORT}", "--address=127.0.0.1"]
    kwargs: dict = {
        "start_new_session": True,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    proc = subprocess.Popen(cmd, **kwargs)
    PID_FILE.write_text(str(proc.pid))
    if not silent:
        print(f"  PID: {proc.pid}")

    # 4. Wait for port + verify actual DB connection
    if not silent:
        print(f"  Waiting for port {DB_PORT} ...", end="", flush=True)
    for i in range(30):
        time.sleep(1)
        if _is_port_listening(DB_PORT):
            if not silent:
                print(f" listening ({i+1}s)")
            break
        if not silent:
            print(".", end="", flush=True)
    else:
        raise RuntimeError(f"cloud-sql-proxy did not start on port {DB_PORT} after 30s")

    # Verify actual DB connection (proxy may be up but auth could still fail)
    if not silent:
        print("  Verifying DB connection ...", end="", flush=True)
    for attempt in range(5):
        time.sleep(1)
        if _test_connection(password, quiet=True):
            if not silent:
                print(" OK")
                print("  OK Proxy ready")
            return True
        if not silent:
            print(".", end="", flush=True)

    raise RuntimeError(
        "Proxy started but DB connection failed.\n"
        "  This usually means ADC credentials are not authorised for this Cloud SQL instance.\n"
        "  Try: gcloud auth application-default login"
    )

def stop_proxy():
    """Stop the cloud-sql-proxy (kills known PID + any orphan on the port)."""
    pid = _read_pid()
    killed = False

    if pid and _is_process_running(pid):
        print(f"  Stopping cloud-sql-proxy (PID {pid}) ...")
        _kill_pid(pid)
        killed = True

    # Always do a netstat sweep — catches orphans and stale PID-file cases
    if _is_port_listening(DB_PORT):
        if _kill_port_processes(DB_PORT):
            killed = True
        elif not killed:
            print(f"  Port {DB_PORT} is in use but could not identify PID.")
            print("  Try: python scripts/cloud-sql-proxy.py clean")

    if killed:
        for _ in range(10):
            if not _is_port_listening(DB_PORT):
                break
            time.sleep(0.5)
        print("  OK Stopped")
    else:
        print("  Proxy is not running")

    PID_FILE.unlink(missing_ok=True)

def clean_proxy():
    """Force-kill any process on port {DB_PORT} using netstat, then remove PID file."""
    print(f"  Scanning for processes on port {DB_PORT} ...")
    if not _is_port_listening(DB_PORT):
        print(f"  Port {DB_PORT} is not in use — nothing to clean.")
        PID_FILE.unlink(missing_ok=True)
        return

    if _kill_port_processes(DB_PORT):
        for _ in range(10):
            if not _is_port_listening(DB_PORT):
                break
            time.sleep(0.5)
        if not _is_port_listening(DB_PORT):
            print(f"  OK Port {DB_PORT} is now free.")
        else:
            print(f"  WARNING: Port {DB_PORT} is still occupied after kill attempts.")
    else:
        print(f"  Could not find PID for port {DB_PORT}. Manual cleanup may be required.")

    PID_FILE.unlink(missing_ok=True)

def status_proxy():
    """Show full status: ADC, proxy process, DB connections."""
    print("-" * 52)
    print("Cloud SQL Proxy -- Status")
    print("-" * 52)

    # ADC
    adc_valid, adc_reason = _check_adc()
    adc_icon = "OK" if adc_valid else "FAIL"
    print(f"  ADC credentials : {adc_icon} {adc_reason}")
    if not adc_valid:
        print()
        print("  Fix: python3 scripts/wsl2-gcloud-auth.py")
        print()

    # Proxy process
    pid = _read_pid()
    port_ok = _is_port_listening(DB_PORT)
    proc_alive = pid and _is_process_running(pid)
    actual_pid = _find_port_pid(DB_PORT) if port_ok else None
    stale = port_ok and not proc_alive and actual_pid and actual_pid != pid

    print(f"  PID file        : {PID_FILE.name} ({'found' if PID_FILE.exists() else 'missing'})")
    print(f"  Known PID       : {pid or 'none'}  ({'alive' if proc_alive else 'not running'})")
    print(f"  Port {DB_PORT}        : {'LISTENING' if port_ok else 'NOT LISTENING'}", end="")
    if actual_pid:
        tag = f"  [netstat PID {actual_pid}]"
        if stale:
            tag += "  STALE -- run: python scripts/cloud-sql-proxy.py clean"
        print(tag)
    else:
        print()

    # DB connections
    if port_ok and adc_valid:
        print()
        try:
            password = _get_password()
        except RuntimeError as e:
            print(f"  FAIL Cannot get password: {e}")
            return False

        print("  DB connections:")
        all_ok = True
        for short, full in [("om", "om_db"), ("ar", "ar_db"), ("ap", "ap_db"), ("office_manager", "office_manager_db"), ("finance", "finance_db")]:
            ok = _test_connection(password, db_name=full, quiet=True)
            icon = "OK" if ok else "FAIL"
            print(f"    {icon}  {short:16s} ({full})")
            if not ok:
                all_ok = False
    elif port_ok:
        print("  DB connections  : skipped (ADC invalid)")
        all_ok = False
    else:
        print("  DB connections  : skipped (proxy not listening)")
        all_ok = False

    # Cloud SQL instance
    print()
    print(f"  Instance        : {INSTANCE_CONNECTION_NAME}")
    print(f"  Project         : {PROJECT_ID}")
    print()

    return port_ok and adc_valid

# -- SQL execution --------------------------------------------------------------

def _fmt_table(cols: list[str], rows: list[tuple]) -> str:
    """Format query results as an aligned table."""
    if not cols:
        return ""
    widths = [len(c) for c in cols]
    for row in rows:
        for i, v in enumerate(row):
            widths[i] = max(widths[i], len(str(v) if v is not None else "NULL"))

    sep = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    header = "| " + " | ".join(c.ljust(widths[i]) for i, c in enumerate(cols)) + " |"
    data_rows = [
        "| " + " | ".join((str(v) if v is not None else "NULL").ljust(widths[i]) for i, v in enumerate(row)) + " |"
        for row in rows
    ]
    return "\n".join([sep, header, sep] + data_rows + [sep])

def run_sql(sql: str, db_name: str = None, autocommit: bool = True, silent: bool = False) -> int:
    """
    Execute SQL against Cloud SQL via the proxy.

    Starts the proxy if not running.
    Validates ADC and resolves the DB short name.
    Returns the rowcount (for DML) or number of result rows (for SELECT).
    """
    db = _resolve_db(db_name)

    # Ensure proxy is up (also validates ADC)
    start_proxy(silent=True)

    password = _get_password()
    conn = _connect(password, db)
    if autocommit:
        conn.autocommit = True

    rowcount = 0
    try:
        cur = conn.cursor()
        if not silent:
            print(f"  [{db}] {sql[:120]}{'...' if len(sql) > 120 else ''}")
        cur.execute(sql)

        # SELECT -- print table
        if cur.description:
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
            print(_fmt_table(cols, rows))
            rowcount = len(rows)
            print(f"  ({rowcount} row{'s' if rowcount != 1 else ''})")
        else:
            # DML / DDL
            rowcount = cur.rowcount if cur.rowcount >= 0 else 0
            if not silent:
                print(f"  OK  {rowcount} row{'s' if rowcount != 1 else ''} affected")

        if not autocommit:
            conn.commit()
    finally:
        conn.close()

    return rowcount

# -- Main -----------------------------------------------------------------------


def main():
    # The 2026-06-12 "SIPP universe" pin (CLOUDSDK_CONFIG=~/.config/gcloud-sipp)
    # was retired by the 2026-08-14 owner decision (docs/internal/DECISIONS.md): GCP
    # tooling now uses the operator's default gcloud identity. A leftover
    # gcloud-sipp directory is deliberately ignored — its credentials are
    # expired and re-pinning them made every proxy start fail. Set
    # CLOUDSDK_CONFIG explicitly to override.
    parser = argparse.ArgumentParser(
        description="Cloud SQL Proxy lifecycle manager + SQL runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
DB short names:  om  ar  ap  office_manager  (or full names: om_db, ap_db, ...)

Examples:
  python scripts/cloud-sql-proxy.py start
  python scripts/cloud-sql-proxy.py status
  python scripts/cloud-sql-proxy.py login

  python scripts/cloud-sql-proxy.py query "SELECT status, COUNT(*) FROM invoices GROUP BY status" --db ap
  python scripts/cloud-sql-proxy.py query "SELECT * FROM incident_tracker WHERE status != 'CLOSED' LIMIT 10" --db om
  python scripts/cloud-sql-proxy.py alter "UPDATE invoices SET status='pending_approval' WHERE status='task_created'" --db ap
  python scripts/cloud-sql-proxy.py alter "ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS ae_normal_at TEXT" --db om
        """,
    )

    sub = parser.add_subparsers(dest="command")

    sub.add_parser("start",   help="Start cloud-sql-proxy (validates ADC first)")
    sub.add_parser("stop",    help="Stop cloud-sql-proxy (netstat sweep included)")
    sub.add_parser("restart", help="Restart cloud-sql-proxy")
    sub.add_parser("status",  help="Full status: ADC + proxy + all DB connections")
    sub.add_parser("clean",   help=f"Force-kill any process on port {DB_PORT} via netstat")
    sub.add_parser("port",    help="Print the port the proxy listens on (for scripts)")
    sub.add_parser("login",   help="Refresh GCP Application Default Credentials (opens browser)")
    sub.add_parser("ensure",  help="Start proxy if not running (silent mode)")

    for name, help_text in [
        ("query", "Run a SQL SELECT (pretty-printed table output)"),
        ("alter", "Run DML / DDL with autocommit (UPDATE, INSERT, ALTER, CREATE, ...)"),
    ]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("sql", help="SQL statement to execute")
        p.add_argument(
            "--db", default=None,
            help="Database: om | ar | ap | office_manager  (default: om)",
        )

    args = parser.parse_args()

    key = _prefer_service_account_key(args.command)
    if key is not None and args.command in ("start", "restart", "status"):
        print(f"  Credentials    : service-account key {key.name}")

    if not args.command:
        parser.print_help()
        sys.exit(1)

    try:
        if args.command == "port":
            print(DB_PORT)

        elif args.command == "start":
            start_proxy()

        elif args.command == "stop":
            stop_proxy()

        elif args.command == "restart":
            stop_proxy()
            time.sleep(1)
            start_proxy()

        elif args.command == "status":
            status_proxy()

        elif args.command == "clean":
            clean_proxy()

        elif args.command == "login":
            print("  Launching WSL2-compatible gcloud auth flow ...")
            print("  (copy-paste the URL into a browser, then paste the code back)")
            print()
            subprocess.run([sys.executable, str(Path(__file__).parent / "wsl2-gcloud-auth.py")],
                           check=False)

        elif args.command == "ensure":
            if not _is_port_listening(DB_PORT):
                start_proxy(silent=True)
            else:
                # Verify connection is actually working; restart if stale
                try:
                    password = _get_password()
                    if not _test_connection(password, quiet=True):
                        start_proxy(silent=False)
                except Exception:
                    start_proxy(silent=False)

        elif args.command in ("query", "alter"):
            run_sql(args.sql, db_name=args.db)

    except RuntimeError as e:
        print(f"\n  ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n  Interrupted")
        sys.exit(1)

if __name__ == "__main__":
    main()
