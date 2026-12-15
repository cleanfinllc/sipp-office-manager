"""
run_om_manager.py -- Daily O&M pipeline orchestrator.

Runs scripts 1 -> 2 -> 3 in sequence each morning at 7:00 AM.
Any script that fails is logged; the pipeline continues to the next step
unless the failure is fatal (e.g. DB not found).

Steps:
  1. 1_parse_alsoEnergy.py  -- Parse AE alert emails + daily brief
  2. 2_triage.py            -- Classify priority, batch timeouts, no-reply flags
  3. 3_dispatch.py          -- Send / draft vendor dispatch emails

Usage:
  python scripts\\run_om_manager.py           # standard daily run
  python scripts\\run_om_manager.py --dry-run  # no DB writes; summary email still sent
  python scripts\\run_om_manager.py --step 2   # run a single step (1, 2, or 3)
"""

import sys
import os
import json
import subprocess
import argparse
import html
import logging
from datetime import datetime

def _parse_dt(dt_str):
    """Strip tzinfo from DB ISO strings so arithmetic with datetime.now() is safe."""
    if not dt_str:
        return None
    dt = datetime.fromisoformat(str(dt_str))
    return dt.replace(tzinfo=None) if dt.tzinfo else dt

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))

sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, REPO_ROOT)
from core.config_loader import get_config, module_config_path
CONFIG = get_config()
OM_CONFIG_PATH = module_config_path("om-manager", "om-config.json")

PIPELINE_SCRIPTS = [
    ("1-parse-alsoEnergy.py", "Parse AlsoEnergy alerts and daily brief"),
    # Runs before triage so a site issue reported by a vendor overnight is
    # classified and dispatched in the same pass as telemetry incidents.
    ("6-vendor-reports.py",   "Scan vendor email for reported site issues"),
    # Service reports, completions, invoices and payments from known vendors
    # attach to the open tickets they prove something about, BEFORE triage so
    # Check 4 can move a confirmed non-telemetry ticket to PENDING_CLOSEOUT in
    # the same pass.
    ("7-vendor-correspondence.py", "Match vendor correspondence to open tickets"),
    ("2-triage.py",           "Classify incidents and check lifecycle conditions"),
    ("3-dispatch.py",         "Send / draft vendor dispatch emails"),
    # Runs AFTER dispatch so it sees the drafts this pass created. Shadow by
    # default: it records what it would do; raising an action's autonomy is a
    # human edit in config/om-agent.json.
    ("8-case-agent.py",       "Case agent (shadow)"),
]

# `--step N` means the script NUMBERED N, not the Nth list entry. Indexing the
# list made "--step 2 (triage)" run 6-vendor-reports the day intake was
# inserted ahead of triage, and every later insertion shifted it again.
STEP_BY_NUMBER = {int(name.split("-", 1)[0]): (name, desc)
                  for name, desc in PIPELINE_SCRIPTS}


def setup_logging(config):
    logs_dir = os.path.join(PROJECT_ROOT, config["paths"].get("logs_dir", "logs"))
    os.makedirs(logs_dir, exist_ok=True)
    log_path = os.path.join(logs_dir, f"{datetime.now().strftime('%Y-%m-%d')}_om_manager.log")

    # The emailed "Run Log" reads this file, and nothing ever wrote it: the
    # section was empty on every run. Truncate it (one file per run) and attach
    # a handler so this runner's own lines land in it; run_step() appends each
    # step's output as it streams.
    global _RUN_LOG_PATH
    _RUN_LOG_PATH = log_path
    open(log_path, "w", encoding="utf-8").close()
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_om_run_log", False):
            root.removeHandler(h)
            h.close()
    fh = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    fh._om_run_log = True
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root.addHandler(fh)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    return log_path

_RUN_LOG_PATH = None

# Step-specific argv, appended verbatim. The case agent must run its pipeline
# pass (not the mail poll that a bare invocation defaults to), keyed by THIS
# run so a retried run cannot double-act. Built per run in main().
def step_args_for(script_name, run_key, dispatch_incident=""):
    if script_name == "8-case-agent.py":
        return ["--open", "--trigger", "pipeline", "--trigger-key", run_key]
    if script_name == "3-dispatch.py" and dispatch_incident:
        return ["--dispatch-incident", dispatch_incident]
    return []


def dispatch_incident_ids(value) -> str:
    """Validated ``--dispatch-incident`` value: comma-separated positive ints.

    Reached from the orchestrator's approved ``dispatch_incidents`` action (a
    Cloud Run job cannot run 3-dispatch.py directly; it runs this wrapper)."""
    ids = [p.strip() for p in str(value or "").split(",") if p.strip()]
    if not ids or not all(p.isdigit() and int(p) > 0 for p in ids):
        raise argparse.ArgumentTypeError("expects comma-separated ticket ids, e.g. 153,325")
    return ",".join(ids)


def run_step(script_name, description, extra_args, dry_run, run_key="", dispatch_incident=""):
    script_path = os.path.join(SCRIPT_DIR, script_name)
    # Forward a flag only to a step whose argparse defines it: 1, 2, 3, 6 and 7
    # have no --no-email, so forwarding it to every step made argparse exit 2
    # and failed the whole pipeline. Derived, not hand-listed.
    from core.script_flags import long_options
    accepted = long_options(script_path)
    extra_args = [a for a in extra_args if not a.startswith("--") or a in accepted]
    cmd = [sys.executable, script_path] + extra_args + step_args_for(
        script_name, run_key, dispatch_incident)
    if dry_run:
        cmd.append("--dry-run")

    logging.info(f"--- {description} ({script_name})")
    # Stream the step's output to our stdout AND the run-log file, so the
    # emailed Run Log carries what each step did, not only "completed OK".
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", bufsize=1)
    log_fh = None
    if _RUN_LOG_PATH:
        try:
            log_fh = open(_RUN_LOG_PATH, "a", encoding="utf-8")
        except OSError:
            log_fh = None
    try:
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            if log_fh:
                log_fh.write(line)
                log_fh.flush()
    finally:
        proc.wait()
        if log_fh:
            log_fh.close()
    result = proc

    if result.returncode == 0:
        logging.info(f"    [OK]  {script_name} completed OK")
    elif result.returncode == 2:
        logging.warning(f"    [!]  {script_name} completed DEGRADED (exit 2) -- "
                        "it ran, but an input or side effect was incomplete")
    else:
        logging.error(f"    [X]  {script_name} exited with code {result.returncode}")
    return StepResult(result.returncode)


class StepResult(int):
    """A step's exit code that is truthy only when the step fully succeeded, so
    existing ``if ok`` / ``sum(1 for v in results.values() if v)`` readers keep
    working while the code itself survives to ``_exit_code``."""

    def __bool__(self):
        return int(self) == 0


def _exit_code(results) -> int:
    """Worst step wins: 1 if any step crashed, else 2 if any ran degraded.

    The runner used to exit 1 for ANY non-zero step, so a step reporting
    "degraded" (exit 2: one site unpolled, one draft failed) made the whole
    daily O&M run a failure/high and looked identical to a crash."""
    codes = [0 if v is True else 1 if v is False else int(v) for v in results.values()]
    if any(c not in (0, 2) for c in codes):
        return 1
    return 2 if any(c == 2 for c in codes) else 0

# -- Daily summary email (always sends, even in --dry-run) ---------------------

def _get_mail_provider(config):
    """Build the mail provider for the daily summary (backlog W9.4).

    `config/tenant.json -> mail_provider` selects the backend; purpose="om"
    resolves the O&M mailbox. Token lookup mirrors the old get_email_client:
    per-purpose token then the shared credentials file.
    """
    from core.providers.mail import get_mail_provider
    try:
        return get_mail_provider(purpose="om")
    except Exception as exc:
        print(f"WARNING: mail auth failed for the daily summary: {exc}")
        return None

def _send_summary_email(config, log_path, results, dry_run):
    """Send daily O&M summary email to admin — styled HTML matching AP Checker."""
    try:
        provider = _get_mail_provider(config)
    except Exception as e:
        logging.warning(f"Could not authenticate mail for summary email: {e}")
        return

    # Read log content (already truncated to this run by mode='w')
    log_content = ""
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            log_content = f.read()
    except Exception:
        pass

    # Query open incidents from DB
    real_project_root = os.path.dirname(os.path.dirname(PROJECT_ROOT))
    sys.path.insert(0, real_project_root)
    from db.connection import get_connection
    conn = get_connection("om")

    try:
        incidents = conn.execute("""
            SELECT incident_id, ae_site_name, ae_inverter_name, fault_type,
                   priority, status, detected_at
            FROM incident_tracker
            WHERE status NOT IN ('CLOSED', 'RESOLVED')
            ORDER BY detected_at
        """).fetchall()
    except Exception:
        incidents = []
    finally:
        conn.close()

    now_str = datetime.now().strftime("%B %d, %Y %H:%M")
    today_iso = datetime.now().strftime("%Y-%m-%d")
    prefix = config["email"].get("test_subject_prefix", "") if config.get("mode") == "test" else ""
    dry_tag = " [DRY RUN]" if dry_run else ""
    subject = internal_subject(f"{prefix}O&M Daily Monitoring Report — {today_iso}{dry_tag}")

    # ── Build HTML body (styled like AP Checker) ──────────────────────────────

    # Step results as <ul>
    step_html = "".join(
        f'<li>{"✅" if ok else "⚠️" if ok == 2 and ok is not False else "❌"} {name}: '
        f'{"PASS" if ok else "DEGRADED" if ok == 2 and ok is not False else "FAIL"}</li>'
        for name, ok in results.items()
    )

    # ── Agent section: pending + escalations lead this block ────────────────
    try:
        from core.om_agent.digest import agent_digest_html, collect_agent_digest
        _agent_conn = get_connection("om")
        try:
            step_html += agent_digest_html(collect_agent_digest(_agent_conn))
        finally:
            _agent_conn.close()
    except Exception as _agent_exc:      # the email must still go out
        logging.warning("Agent digest unavailable: %s", _agent_exc)

    # Incidents table
    if incidents:
        incident_rows = []
        for inc in incidents:
            days_open = "?"
            if inc["detected_at"]:
                try:
                    days_open = str((datetime.now() - _parse_dt(inc["detected_at"])).days)
                except Exception:
                    pass

            status = (inc["status"] or "—")
            priority = (inc["priority"] or "—")
            site = (inc["ae_site_name"] or "—")
            inv = (inc["ae_inverter_name"] or "—")
            fault = (inc["fault_type"] or "—")

            # Color-code priority
            pri_color = {"HIGH_PRIORITY": "red", "BATCH": "#cc8800"}.get(priority, "#555")

            incident_rows.append(f"""
            <tr>
              <td>{inc['incident_id']}</td>
              <td><span style="color:{pri_color};font-weight:bold">{status}</span></td>
              <td>{site}</td>
              <td>{inv}</td>
              <td>{fault}</td>
              <td style="text-align:right">{days_open}d</td>
            </tr>""")

        incidents_html = f"""
        <h3>Open Incidents ({len(incidents)})</h3>
        <table border="1" cellpadding="6" cellspacing="0"
               style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:13px">
          <thead style="background:#f0f0f0">
            <tr>
              <th>ID</th><th>Status</th><th>Site</th>
              <th>Inverter</th><th>Fault</th><th>Age</th>
            </tr>
          </thead>
          <tbody>{"".join(incident_rows)}</tbody>
        </table>"""
    else:
        incidents_html = """
        <h3>Open Incidents (0)</h3>
        <p>✅ No open incidents — all sites operating normally.</p>"""

    # Run log in grey box (matching AP Checker style)
    log_html = ""
    if log_content:
        log_html = f"""
        <h3>Run Log</h3>
        <pre style="background:#f8f8f8;padding:12px;border:1px solid #ddd;font-size:11px;
                    font-family:monospace;white-space:pre-wrap;max-height:500px;overflow-y:auto">{html.escape(log_content[-30000:])}</pre>"""

    body_html = f"""
    <html><body style="font-family:Arial,sans-serif;font-size:14px;color:#222">
    <h2 style="color:#1a4e8a">O&M Manager Daily Monitoring Report{dry_tag}</h2>
    <p>{now_str} &nbsp;|&nbsp; Mode: {config.get('mode', 'production').upper()}</p>

    <h3>This Run</h3>
    <ul>{step_html}</ul>

    {incidents_html}

    {log_html}

    <p style="color:#888;font-size:12px;margin-top:24px">
      Sent automatically by O&M Manager. Review Gmail drafts for any vendor dispatch emails.
    </p>
    </body></html>
    """

    # Build and send email
    to_email   = config["email"].get("weekly_report_recipient") or getattr(CONFIG, "notification_email", None) or CONFIG.admin_email
    from_email = config["email"].get("oauth_account")           or CONFIG.gmail.get("from_email", CONFIG.admin_email)

    if not provider:
        logging.warning("Daily summary email skipped — mail not configured")
        return
    # send_message applies internal_subject() (idempotent — subject already
    # prefixed above) and carries the HTML body structurally (W9.3).
    provider.send_message(
        to=to_email,
        subject=subject,
        body=log_content or "(no log)",
        html_body=body_html,
        from_addr=from_email,
    )
    logging.info(f"Daily summary email sent to {to_email}")

def main():
    parser = argparse.ArgumentParser(description="Daily O&M pipeline orchestrator.")
    parser.add_argument("--dry-run",   action="store_true", help="Pass --dry-run to all scripts")
    parser.add_argument("--no-email",  action="store_true", help="Pass --no-email to all scripts")
    parser.add_argument("--step",      type=int, choices=sorted(STEP_BY_NUMBER),
                        help="Run only the script with this number "
                             "(1=parse, 6=vendor reports, 7=vendor correspondence, "
                             "2=triage, 3=dispatch)")
    parser.add_argument("--dispatch-incident", type=dispatch_incident_ids, default=None,
                        metavar="ID[,ID...]",
                        help="Dispatch only these MONITORING/BATCH_QUEUE tickets: runs step 3 "
                             "alone with 3-dispatch.py --dispatch-incident")
    args = parser.parse_args()
    if args.dispatch_incident:
        args.step = 3

    config_path = OM_CONFIG_PATH
    with open(config_path) as f:
        config = json.load(f)

    log_path = setup_logging(config)
    mode     = config.get("mode", "test")

    logging.info("=" * 60)
    logging.info(f"O&M Manager -- Daily Run  [mode={mode.upper()}]")
    logging.info(f"Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    if args.dry_run:
        # Be precise: the daily summary email is sent even in --dry-run (see
        # _send_summary_email). Claiming "no Gmail calls" contradicted the very
        # next log line and made the run supervisor flag a healthy run as failed.
        logging.info("DRY-RUN mode -- no DB writes, no vendor dispatch "
                     "(daily summary email is still sent)")
    logging.info("=" * 60)

    # Verify PostgreSQL connectivity
    try:
        from db.connection import get_connection
        get_connection("om").close()
    except RuntimeError as e:
        logging.error(str(e))
        sys.exit(1)

    steps = PIPELINE_SCRIPTS
    if args.step:
        steps = [STEP_BY_NUMBER[args.step]]

    # --no-email is forwarded only to steps that define it (see run_step) and
    # also suppresses this runner's own daily summary email below.
    extra_args = []
    if args.no_email:
        extra_args.append("--no-email")
    results = {}
    run_key = datetime.now().strftime("%Y-%m-%dT%H:%M:%S") + "-" + str(os.getpid())
    for script_name, description in steps:
        ok = run_step(script_name, description, extra_args, args.dry_run, run_key,
                      args.dispatch_incident or "")
        results[script_name] = ok

    logging.info("=" * 60)
    passed = sum(1 for v in results.values() if v)
    degraded = sum(1 for v in results.values() if v is not False and v == 2)
    failed = len(results) - passed - degraded
    logging.info(f"Pipeline complete -- {passed} passed, {degraded} degraded, {failed} failed")
    if failed:
        logging.warning("Review errors above. Check logs for details.")
    logging.info(f"Log: {log_path}")
    logging.info("=" * 60)

    # Always send daily summary email (even in --dry-run)
    if not args.no_email:
        try:
            _send_summary_email(config, log_path, results, args.dry_run)
        except Exception as e:
            logging.warning(f"Summary email failed: {e}")

    rc = _exit_code(results)
    if rc == 2:
        print("Exit code 2 = DEGRADED: every step ran, at least one reported an "
              "incomplete input or side effect (see [!] above). 0 = complete, 1 = a step crashed.")
    sys.exit(rc)

from core.logging_config import configure_logging
from core.email_subject import internal_subject
configure_logging()

if __name__ == "__main__":
    main()