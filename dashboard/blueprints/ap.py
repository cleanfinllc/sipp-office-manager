"""ap blueprint — routes extracted from dashboard/app.py."""
from flask import Blueprint
import hashlib
import json
import os
import subprocess
import sys
from core.audit_log import write_audit_event
from core.auth import require_role
from core.logging_config import strip_ansi
from datetime import datetime
from db.connection import get_connection
from flask import jsonify, request as flask_request
from dashboard.state import (
    AGENT_RUN_CONFIGS,
    ROOT,
    VENDOR_MAP_PATH,
    _TRIAGE_CACHE_TTL,
    _derive_vendor_from_sender,
    _get_ap_inbox_root,
    _iap_actor,
    _invalidate_triage_cache,
    _parse_dt,
    _triage_cache,
    _triage_cache_lock,
    _start_local_agent,
    _trigger_cloud_run_job,
    agent_dispatch_mode,
    history,
    logger,
)

ap_bp = Blueprint("ap", __name__)

# The AP module's status sets (D6) — the one definition of "open", "active" and
# "terminal". Imported at module level for the constants only; the helpers the
# tests monkeypatch (get_or_default_store, reconcile_inbox) are still imported
# lazily inside each route.
_AP_SCRIPTS = os.path.join(str(ROOT), "modules", "ap-checker", "scripts")
if _AP_SCRIPTS not in sys.path:
    sys.path.insert(0, _AP_SCRIPTS)
from _common import (  # noqa: E402
    ACTIVE_STATUSES, APPROVABLE_STATUSES, OPEN_STATUSES, TERMINAL_STATUSES,
    TRIAGE_STATUSES, UNDISMISSABLE_STATUSES, sql_in,
)

@ap_bp.route("/api/ap/invoices")
@require_role("admin", "finance")
def api_ap_invoices():
    """Return invoices from ap_db for the AP Console."""
    status_filter = flask_request.args.get("status", "open")
    try:
        with get_connection("ap") as conn:
            if status_filter == "open":
                rows = conn.execute(f"""
                    SELECT id, vendor_name, invoice_number, amount_due, currency,
                           due_date, billed_to_llc, status, inbox_path, fetched_at,
                           filed_at, error_message, intake_note AS note
                    FROM invoices
                    WHERE status IN {sql_in(OPEN_STATUSES)}
                    ORDER BY
                      CASE status
                        WHEN 'pending_approval' THEN 0
                        WHEN 'parsed' THEN 1
                        WHEN 'approved' THEN 2
                        WHEN 'fetched' THEN 3
                        ELSE 4
                      END,
                      due_date ASC NULLS LAST
                """).fetchall()
            else:
                rows = conn.execute("""
                    SELECT id, vendor_name, invoice_number, amount_due, currency,
                           due_date, billed_to_llc, status, inbox_path, fetched_at,
                           filed_at, error_message, intake_note AS note
                    FROM invoices
                    ORDER BY fetched_at DESC
                    LIMIT 200
                """).fetchall()

        result = []
        now = datetime.now()
        for r in rows:
            d = dict(r)
            if d.get("due_date"):
                try:
                    due_dt = datetime.strptime(str(d["due_date"])[:10], "%Y-%m-%d")
                    d["days_until_due"] = (due_dt - now).days
                except Exception:
                    d["days_until_due"] = None
            else:
                d["days_until_due"] = None
            if d.get("fetched_at"):
                try:
                    fetched = _parse_dt(d["fetched_at"])
                    d["days_open"] = (now - fetched).days
                except Exception:
                    d["days_open"] = None
            else:
                d["days_open"] = None
            result.append(d)
        return jsonify(result)
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/summary")
@require_role("admin", "finance")
def api_ap_summary():
    """Counts and open amount over EVERY invoice row, for the KPI strip.

    The strip used to be computed in the browser from whatever list was on
    screen. The "All" view is capped at 200 rows, so it showed "Total Open 200",
    "Pending Approval 24" (35 in the database) and a total that summed deleted
    and review rows (2026-11-13). KPIs are a database question.
    """
    try:
        with get_connection("ap") as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n, COALESCE(SUM(amount_due), 0) AS amount "
                "FROM invoices GROUP BY status").fetchall()
        by_status = {r["status"]: {"count": int(r["n"]), "amount": float(r["amount"] or 0)}
                     for r in rows}
        open_rows = [by_status[s] for s in OPEN_STATUSES if s in by_status]
        return jsonify({
            "by_status": by_status,
            "open_count": sum(r["count"] for r in open_rows),
            "open_amount": round(sum(r["amount"] for r in open_rows), 2),
            "review_count": by_status.get("review", {}).get("count", 0),
            "total_rows": sum(v["count"] for v in by_status.values()),
        })
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500


@ap_bp.route("/api/ap/approve", methods=["POST"])
@require_role("admin", "finance")
def api_ap_approve():
    """
    Approve an invoice and trigger immediate filing via step4_file.py.
    Body: {"invoice_id": N}
    """
    data = flask_request.get_json(silent=True) or {}
    invoice_id = data.get("invoice_id")
    if not invoice_id:
        return jsonify({"error": "invoice_id required"}), 400
    try:
        invoice_id = int(invoice_id)
    except (TypeError, ValueError):
        return jsonify({"error": "invoice_id must be an integer"}), 400

    try:
        with get_connection("ap") as conn:
            conn.execute(
                f"UPDATE invoices SET status='approved' WHERE id=? AND status IN {sql_in(APPROVABLE_STATUSES)}",
                (invoice_id,)
            )
    except Exception as exc:
        return jsonify({"error": f"DB update failed: {exc}"}), 500

    # The row has left the triage status set (approved), so the cached Drive
    # walk is stale the moment this commits.
    _invalidate_triage_cache()

    script = ROOT / "modules" / "ap-checker" / "scripts" / "step4_file.py"
    if not script.exists():
        return jsonify({"ok": True, "filed": False, "output": "Invoice approved — will file on next scheduled run."})

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--invoice-id", str(invoice_id)],
            cwd=str(script.parent.parent),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        script_ok = result.returncode == 0
        output = strip_ansi(result.stdout + "\n" + result.stderr).strip()[-3000:]
        # Re-check DB. step4_file.py exits 0 for three different outcomes —
        # filed, unrouted, and (via its own except branch) error — so the row is
        # the only truthful account of where the PDF actually went. Reporting
        # returncode alone told the operator "Filed" for an invoice that landed
        # in _Unrouted. The row also carries the destination folder, which the
        # caller would otherwise have to read out of the log text.
        row = None
        try:
            conn2 = get_connection("ap")
            row = conn2.execute(
                "SELECT status, error_message, filed_path, vendor_folder "
                "FROM invoices WHERE id=?", (invoice_id,)
            ).fetchone()
            conn2.close()
        except Exception:
            logger.exception("AP approve: post-filing status re-read failed for invoice %s", invoice_id)

        if row is None:
            # Unverifiable, not assumed-good: fall back to the exit code and say so.
            return jsonify({
                "ok": script_ok, "filed": script_ok, "status": None, "folder": None,
                "output": output, "returncode": result.returncode,
            })

        status = row["status"]
        folder = row["vendor_folder"]
        payload = {
            "ok": status != "error" and script_ok,
            "filed": status == "filed",
            "status": status,
            "folder": folder,
            "filed_path": row["filed_path"],
            "output": output,
            "returncode": result.returncode,
        }
        if status == "error":
            payload["error"] = row["error_message"] or "Filing failed — see output"
        elif status == "unrouted":
            # Not "Retry": api_ap_retry only accepts status='error', and
            # step4 only picks up status='approved', so neither the button nor
            # the script's own "--closeout-only" advice reaches this row.
            payload["error"] = (
                "Moved to Invoices/_Unrouted — no vendor folder matched. "
                "Add the vendor in AP Vendor Editor, then re-import the PDF "
                "from AP Inbox Triage."
            )
        return jsonify(payload)
    except subprocess.TimeoutExpired:
        return jsonify({"ok": True, "filed": False, "output": "Timeout — invoice approved, filing will happen on next run."})
    except Exception as exc:
        return jsonify({"ok": True, "filed": False, "output": str(exc)})

@ap_bp.route("/api/ap/retry", methods=["POST"])
@require_role("admin", "finance")
def api_ap_retry():
    """
    Retry an error-state invoice.
    - Filing errors (error_message starts with 'Filing failed:') → reset to 'pending_approval'
    - Parse/fetch errors → reset to 'fetched' so Step 2 re-runs on next AP checker run
    Body: {"invoice_id": N}
    """
    data = flask_request.get_json(silent=True) or {}
    invoice_id = data.get("invoice_id")
    if not invoice_id:
        return jsonify({"error": "invoice_id required"}), 400
    try:
        with get_connection("ap") as conn:
            row = conn.execute(
                "SELECT error_message FROM invoices WHERE id=? AND status='error'",
                (invoice_id,)
            ).fetchone()
            if not row:
                return jsonify({"error": "Invoice not found or not in error state"}), 404
            err_msg = row["error_message"] or ""
            # Filing errors where the PDF still exists → skip re-parse, go straight to pending_approval.
            # But if the PDF is missing, must go back to fetched so the full pipeline re-runs
            # after --refetch-missing restores the file to Drive.
            filing_err = err_msg.lower().startswith("filing failed:")
            pdf_missing = "not found" in err_msg.lower()
            new_status = "pending_approval" if (filing_err and not pdf_missing) else "fetched"
            conn.execute(
                "UPDATE invoices SET status=?, error_message=NULL WHERE id=?",
                (new_status, invoice_id)
            )
        _invalidate_triage_cache()
        return jsonify({"ok": True, "new_status": new_status})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/dismiss", methods=["POST"])
@require_role("admin", "finance")
def api_ap_dismiss():
    """Mark an invoice as dismissed (cancelled/not payable). Hidden from Open view."""
    data = flask_request.get_json(silent=True) or {}
    invoice_id = data.get("invoice_id")
    if not invoice_id:
        return jsonify({"error": "invoice_id required"}), 400
    try:
        with get_connection("ap") as conn:
            conn.execute(
                f"UPDATE invoices SET status='dismissed', error_message=NULL "
                f"WHERE id=? AND status NOT IN {sql_in(UNDISMISSABLE_STATUSES)}",
                (invoice_id,)
            )
        _invalidate_triage_cache()
        return jsonify({"ok": True})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

# ── On-demand mail fetch ──────────────────────────────────────────────────────
# Nothing else in the AP UI touches Gmail: "Refresh" on AP Invoices re-GETs the
# DB and "Refresh" on Inbox Triage scans Google Drive. New invoice mail only
# arrived on the Monday ap_checker schedule.
#
# Two shapes are forced on this by the deployment, not chosen:
#
#  1. It CANNOT be synchronous. The IAP load balancer in front of the dashboard
#     has a 30s backend timeout (infra/gcp/__main__.py, sipp-dashboard-backend)
#     while a fetch is minutes — max_emails_per_run is 200, and every message
#     costs an attachment download, a Gemini classification and a Drive upload.
#     Past 30s the browser gets a 504 while the work carries on unwatched, which
#     is the documented inbox-triage "cold start" flake. So the trigger returns
#     at once and the client polls /api/ap/fetch-mail/status.
#  2. Progress is measured from SERIAL ID WATERMARKS — one on `runs`, one on
#     `invoices` — never from a timestamp and never by parsing the log. The run
#     row is written by whichever container ran the agent (the job's on cloud,
#     the dashboard's locally), and `runs.started_at` is a NAIVE container-local
#     `datetime.now()`, so any timestamp comparison spans two clock domains.
#     A SERIAL id is monotonic and clock-free.
_FETCH_LOCK_WINDOW_SECS = 20 * 60

def _ap_fetch_running_run() -> dict | None:
    """The in-flight ap_checker run, if one is genuinely still going.

    Bounded at 20 minutes on purpose. reap_orphaned_runs only clears a stranded
    'running' row after SIX HOURS, so keying purely on status would let one
    container rebuild mid-run lock this button out for the rest of the day.
    """
    last = history.get_last_run("ap_checker")
    if not last or last.get("status") != "running":
        return None
    started = _parse_dt(last.get("started_at"))
    if started is None:
        return None
    age = (datetime.now() - started).total_seconds()
    return last if age < _FETCH_LOCK_WINDOW_SECS else None

@ap_bp.route("/api/ap/fetch-mail", methods=["POST"])
@require_role("admin", "finance")
def api_ap_fetch_mail():
    """Pull new invoice mail now: ap_checker steps 1 -> 2 -> 4, no summary email.

    Deliberately admin AND finance, matching every other AP action — a user who
    can approve and file an invoice can pull one in. The CLI args are FIXED, so
    there is no user input to validate and the admin-only /api/execute is left
    exactly as it is.
    """
    busy = _ap_fetch_running_run()
    if busy:
        # Not a DB race — AP is on Cloud SQL and db_init.save_db is commit()+
        # close(), so concurrent writes are safe. The harm is upstream of the
        # DB: save_invoice_to_inbox picks a free Drive filename with a
        # `while store.exists(...)` loop BEFORE the
        # `ON CONFLICT (gmail_message_id, attachment_filename) DO NOTHING`
        # insert, so two runs over one message leave two PDFs in Drive and one
        # invoice row — an orphan `_2.pdf` a human then has to clear out of
        # triage — plus a duplicated Gemini classification per PDF.
        return jsonify({
            "error": "An AP Checker run is already in progress — wait for it to finish.",
            "run_id": busy.get("id"),
        }), 409

    mode = agent_dispatch_mode()
    if mode in ("azure", "aws"):
        return jsonify({"error": f"On-demand agent runs are not yet wired for cloud={mode}"}), 501

    try:
        with get_connection("ap") as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM invoices").fetchone()
        since_invoice_id = int(row["max_id"])
        with get_connection("office_manager") as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM runs").fetchone()
        since_run_id = int(row["max_id"])
    except Exception as exc:
        logger.exception("AP fetch-mail: could not read the id watermarks")
        return jsonify({"error": f"DB read failed: {exc}"}), 500

    # --no-summary: this is a manual pull, not the Monday digest. On the cloud
    # path it travels as a Cloud Run arg override into
    # `office_manager.py run ap_checker --no-summary`, which reaches the script
    # only because agents/ap_checker.py::build_args now maps it.
    cli_args = ["--no-summary"]
    triggered_at = datetime.now().isoformat()
    write_audit_event("agent_run", actor=_iap_actor(),
                      detail={"agent": "ap_checker", "mode": mode, "source": "ap_fetch_mail"},
                      ip_address=flask_request.remote_addr)

    run_id = None
    execution_name = ""
    try:
        if mode == "cloud":
            result = _trigger_cloud_run_job("ap_checker", cli_args)
            execution_name = result.get("execution_name", "")
        else:
            script_path = ROOT / AGENT_RUN_CONFIGS["ap_checker"]["script"]
            if not script_path.exists():
                return jsonify({"error": f"Script not found: {script_path}"}), 500
            run_id, _lines, _done = _start_local_agent("ap_checker", script_path, cli_args)
    except Exception as exc:
        logger.exception("AP fetch-mail: dispatch failed")
        return jsonify({"error": f"Could not start the fetch: {exc}"}), 500

    return jsonify({
        "ok": True,
        "mode": mode,
        "run_id": run_id,
        "execution_name": execution_name,
        "since_invoice_id": since_invoice_id,
        "since_run_id": since_run_id,
        "triggered_at": triggered_at,
    })

@ap_bp.route("/api/ap/fetch-mail/status")
@require_role("admin", "finance")
def api_ap_fetch_mail_status():
    """Poll a fetch started by /api/ap/fetch-mail.

    state: starting | running | done | failed | unknown
    """
    try:
        since_invoice_id = int(flask_request.args.get("since_invoice_id", 0))
        since_run_id = int(flask_request.args.get("since_run_id", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "since_invoice_id and since_run_id must be integers"}), 400
    run_id = flask_request.args.get("run_id")

    # Always answerable, and answerable even when run correlation fails: the
    # rows either landed or they did not. Two rules, both learned from the
    # first live production run:
    #
    #  * `manual:` ids are excluded — api_ap_inbox_import writes them for files
    #    a human pulled off Drive, so a triage import running alongside a fetch
    #    would be reported as mail that arrived.
    #  * `review` rows are counted SEPARATELY, not as invoices. Step 1
    #    classifies each attachment and routes non-invoices (AR payment
    #    notices, statements) to _Review. The first live fetch pulled three
    #    such documents and NO invoices; a single total would have reported
    #    "3 new invoices" to an operator who had none to approve.
    #
    # A row is briefly 'fetched' between step 1 and step 2, so a poll taken
    # mid-run can count it as an invoice before step 2 reclassifies it to
    # review. That self-corrects by the final poll, which is the one that sets
    # the message.
    try:
        with get_connection("ap") as conn:
            row = conn.execute(
                "SELECT count(*) FILTER (WHERE status <> 'review') AS invoices, "
                "       count(*) FILTER (WHERE status =  'review') AS review "
                "FROM invoices "
                "WHERE id > ? AND COALESCE(gmail_message_id, '') NOT LIKE 'manual:%'",
                (since_invoice_id,)
            ).fetchone()
        new_invoices = int(row["invoices"])
        new_review = int(row["review"])
    except Exception as exc:
        logger.exception("AP fetch-mail status: invoice count failed")
        return jsonify({"error": f"DB read failed: {exc}"}), 500

    run = None
    if run_id:
        try:
            run = history.get_run(int(run_id))
        except (TypeError, ValueError):
            run = None
    else:
        # Cloud: the run row is created by the JOB container seconds after the
        # trigger returns, so correlate on the runs id watermark taken at
        # dispatch — the first ap_checker run newer than it is ours. No run yet
        # is "starting", never "done".
        try:
            with get_connection("office_manager") as conn:
                row = conn.execute(
                    "SELECT id FROM runs WHERE agent_key='ap_checker' AND id > ? "
                    "ORDER BY id ASC LIMIT 1", (since_run_id,)
                ).fetchone()
            if row:
                run = history.get_run(int(row["id"]))
        except Exception:
            logger.exception("AP fetch-mail status: run correlation failed")

    if run is None:
        return jsonify({"state": "starting", "new_invoices": new_invoices,
                        "new_review": new_review})

    status = run.get("status")
    state = {"running": "running", "success": "done", "failure": "failed"}.get(status, "unknown")
    return jsonify({
        "state": state,
        "new_invoices": new_invoices,
        "new_review": new_review,
        "run_id": run.get("id"),
        "returncode": run.get("returncode"),
        "headline": run.get("headline"),
        "output": run.get("stdout_tail") or "",
    })

@ap_bp.route("/api/ap/review-queue")
@require_role("admin", "finance")
def api_ap_review_queue():
    """Return EVERY review-status invoice, AR ones included.

    This used to exclude payment_notice / credit_memo as "AR, not AP". The Open
    list already excludes status='review', so those two classifications were
    reachable from NOWHERE in the dashboard: the row existed, its PDF sat in
    Drive, and no screen would show it and no button could act on it. Found
    2026-09-01 — invoice #203 (Invoice 40647 from Northwind Accounting) had been
    invisible since 2026-08-17, and every PPA invoice the AP mailbox receives
    lands in the same hole.

    "Not my queue" is a reason to sort something to the bottom, never a reason
    to make it unreachable. `classification` is returned so the UI can group and
    de-emphasise AR items while still letting a human promote or dismiss one.

    The cap was 200, and on 2026-12-11 the queue held 213: thirteen rows were
    in review, on no screen, the same hole by a different route. The cap is
    now a guard against a runaway intake, not a page size.
    """
    try:
        with get_connection("ap") as conn:
            rows = conn.execute("""
                SELECT id, gmail_message_id, email_sender, email_subject,
                       attachment_filename, inbox_path, error_message,
                       COALESCE(classification, 'other') AS classification,
                       fetched_at
                FROM invoices
                WHERE status = 'review'
                ORDER BY fetched_at DESC
                LIMIT 2000
            """).fetchall()
        result = []
        now = datetime.now()
        for r in rows:
            d = dict(r)
            if d.get("fetched_at"):
                try:
                    fetched = _parse_dt(d["fetched_at"])
                    d["days_in_review"] = (now - fetched).days
                except Exception:
                    d["days_in_review"] = None
            else:
                d["days_in_review"] = None
            result.append(d)
        return jsonify(result)
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

def _reclassify_review_row(conn, invoice_id, action: str, vendor_name: str | None = None):
    """Promote one review-status row to the AP pipeline, or dismiss it.

    The one implementation behind the per-row buttons and the bulk bar, so the
    duplicate guard and the PDF move cannot differ between them. Does NOT
    commit: the caller owns the transaction. Returns (http_status, payload).

    Dismiss KEEPS `error_message`. It used to set it NULL, which erased the
    classifier's reason the moment a human agreed with it — and that reason is
    the only record of WHY the intake let the document in, which is what an
    intake-noise review needs (2026-12-11: 213 rows in review, almost all junk).
    """
    row = conn.execute(
        "SELECT id, status, inbox_path, vendor_name, email_sender, attachment_filename "
        "FROM invoices WHERE id=? AND status='review'",
        (invoice_id,),
    ).fetchone()
    if not row:
        return 404, {"ok": False, "error": "Invoice not found or not in review status"}

    if action == "dismiss":
        conn.execute(
            "UPDATE invoices SET status='dismissed' WHERE id=? AND status='review'",
            (invoice_id,),
        )
        return 200, {"ok": True, "new_status": "dismissed",
                     "inbox_path": row["inbox_path"]}

    # Resolve vendor name: caller > DB > email domain guess
    vendor = (
        vendor_name
        or row["vendor_name"]
        or _derive_vendor_from_sender(row["email_sender"] or "")
    )

    # Dedup guard (OPEN_WORK.md item 3). Promoting UPDATEs this row to
    # status='fetched'; a separately-ingested copy of the same invoice
    # could already exist as another active row (e.g. imported into the
    # inbox as a 'manual:<hash>' row, or fetched from Gmail as a real
    # message id). The Gmail-path dedup keys can never see copies
    # created on the other path, so check here for an existing ACTIVE
    # row with the same attachment and refuse to create a duplicate.
    # The row being promoted itself is status='review' and is excluded
    # in SQL — a post-hoc Python id check would be a race, since
    # fetchone() without ORDER BY is not deterministic.
    dup = conn.execute(
        "SELECT id, status, gmail_message_id FROM invoices "
        "WHERE attachment_filename = %s "
        f"  AND status IN {sql_in(ACTIVE_STATUSES)} "
        "  AND id <> %s",
        (row["attachment_filename"], invoice_id),
    ).fetchone()
    if dup is not None:
        return 409, {
            "ok": False,
            "error": (
                f"Already active as invoice #{dup['id']} (status "
                f"{dup['status']}, {dup['gmail_message_id']}) — "
                f"not promoting a duplicate."
            ),
        }

    # Move PDF from _Review/ to Inbox/<vendor>/ via storage provider
    new_inbox_path = row["inbox_path"]
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'modules', 'ap-checker', 'scripts'))
        from _common import get_or_default_store, safe_filename, relocate_inbox_file
        store = get_or_default_store()
        inbox_root = _get_ap_inbox_root()
        dest_folder = f"{inbox_root}/{safe_filename(vendor)}"
        store.makedirs(dest_folder)
        new_inbox_path = relocate_inbox_file(conn, store, row["inbox_path"], dest_folder)
    except Exception as move_exc:
        # Non-fatal: log and continue promoting in DB even if move fails
        logger.warning("review-reclassify: PDF move failed",
                       invoice_id=invoice_id, error=str(move_exc))

    # A person promoting a row Step 2 flagged `duplicate` has looked at
    # it and says it is real: 'duplicate_ok' tells the re-parse to skip
    # the vendor + invoice-number check, otherwise the row would bounce
    # straight back to review.
    conn.execute(
        "UPDATE invoices SET status='fetched', error_message=NULL, "
        "classification = CASE WHEN classification = 'duplicate' "
        "                      THEN 'duplicate_ok' ELSE classification END, "
        "inbox_path=?, vendor_name=COALESCE(vendor_name, ?) WHERE id=?",
        (new_inbox_path, vendor, invoice_id),
    )
    return 200, {"ok": True, "new_status": "fetched", "inbox_path": new_inbox_path}


@ap_bp.route("/api/ap/review-reclassify", methods=["POST"])
@require_role("admin", "finance")
def api_ap_review_reclassify():
    """Promote a review-status PDF to the AP pipeline (status → fetched) or dismiss it.

    Body: {"invoice_id": N, "action": "promote"|"dismiss", "vendor_name": "optional"}

    On promote: moves the PDF from Inbox/_Review/ to Inbox/<vendor>/ and updates
    inbox_path in the DB so step 2 can locate it.
    """
    data = flask_request.get_json(silent=True) or {}
    invoice_id = data.get("invoice_id")
    action = data.get("action")
    if not invoice_id or action not in ("promote", "dismiss"):
        return jsonify({"error": "invoice_id and action (promote|dismiss) required"}), 400
    try:
        conn = get_connection("ap")
        try:
            code, payload = _reclassify_review_row(conn, invoice_id, action,
                                                   data.get("vendor_name"))
            if code == 200:
                conn.commit()
        finally:
            conn.close()
        if code == 200:
            _invalidate_triage_cache()
            return jsonify(payload)
        return jsonify(payload), code
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500


# Promote moves a Drive file per row (~0.65 s measured for the trash batch), so
# it shares the trash batch's bound and stays well under the load balancer's
# cut. Dismiss is one UPDATE per row and takes a larger batch. The client
# chunks to these numbers; the server refuses a larger batch, never truncates.
_AP_REVIEW_MAX_BATCH = {"promote": 10, "dismiss": 100}


def _review_batch_ids(raw) -> list[int] | None:
    """Positive integer ids, de-duplicated in order; None if any is invalid.

    Same rule as /api/ap/parse: `int()` alone takes JSON `true` as invoice 1
    and truncates 231.9 to 231.
    """
    if not isinstance(raw, list) or not raw:
        return None
    out: list[int] = []
    for v in raw:
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            n = v
        elif isinstance(v, str) and v.strip().isdigit():
            n = int(v.strip())
        else:
            return None
        if n <= 0:
            return None
        if n not in out:
            out.append(n)
    return out


@ap_bp.route("/api/ap/review-bulk", methods=["POST"])
@require_role("admin", "finance")
def api_ap_review_bulk():
    """Promote or dismiss many review rows at once (the Review Queue's bulk bar).

    Body: {"invoice_ids": [N, ...], "action": "promote"|"dismiss"}

    Each row goes through `_reclassify_review_row` — the same duplicate guard
    and PDF move as the per-row buttons — and is committed on its own, so one
    refused or failing row never undoes the rows before it. The response lists
    every id with its outcome; a row that left `review` in the meantime is
    reported `not_in_review`, not counted as done.
    """
    data = flask_request.get_json(silent=True) or {}
    action = data.get("action")
    if action not in _AP_REVIEW_MAX_BATCH:
        return jsonify({"error": "action must be promote or dismiss"}), 400
    ids = _review_batch_ids(data.get("invoice_ids"))
    if ids is None:
        return jsonify({"error": "invoice_ids must be a non-empty list of positive integers"}), 400
    limit = _AP_REVIEW_MAX_BATCH[action]
    if len(ids) > limit:
        return jsonify({"error": f"at most {limit} ids per {action} request"}), 400

    results = []
    try:
        conn = get_connection("ap")
        try:
            for invoice_id in ids:
                try:
                    code, payload = _reclassify_review_row(conn, invoice_id, action)
                except Exception as exc:
                    conn.rollback()
                    logger.exception("review-bulk: row failed", invoice_id=invoice_id)
                    results.append({"id": invoice_id, "outcome": "error",
                                    "error": str(exc)[:200]})
                    continue
                if code == 200:
                    conn.commit()
                    results.append({"id": invoice_id, "outcome": payload["new_status"]})
                else:
                    conn.rollback()
                    results.append({"id": invoice_id,
                                    "outcome": "not_in_review" if code == 404 else "refused",
                                    "error": payload.get("error", "")})
        finally:
            conn.close()
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

    done = [r["id"] for r in results if r["outcome"] in ("fetched", "dismissed")]
    if done:
        _invalidate_triage_cache()
    write_audit_event("ap_review_bulk", actor=_iap_actor(),
                      detail={"action": action, "requested": len(ids), "done": done},
                      ip_address=flask_request.remote_addr)
    return jsonify({"ok": True, "action": action, "done": len(done),
                    "failed": len(results) - len(done), "results": results})

# ── Filing audit (step5_audit.py) ─────────────────────────────────────────────
# The weekly audit writes PROPOSALS; these routes are the only place one is
# acted on, and only by a person. Approving a refile points the rows at the
# vendor's folder and starts step 4 (--closeout-only) to move the files.

def _audit_module():
    import step5_audit
    return step5_audit


def _start_ap_closeout() -> dict:
    """Start `ap_checker --closeout-only`, unless an AP run is already going
    (it files the same rows). Never raises: the approval stands either way."""
    if _ap_fetch_running_run():
        return {"started": False, "why": "an AP run is in progress; it files these rows"}
    mode = agent_dispatch_mode()
    args = ["--closeout-only"]
    try:
        if mode == "cloud":
            r = _trigger_cloud_run_job("ap_checker", args)
            return {"started": True, "execution_name": r.get("execution_name", "")}
        if mode in ("azure", "aws"):
            return {"started": False, "why": f"on-demand runs not wired for cloud={mode}"}
        script_path = ROOT / AGENT_RUN_CONFIGS["ap_checker"]["script"]
        run_id, _lines, _done = _start_local_agent("ap_checker", script_path, args)
        return {"started": True, "run_id": run_id}
    except Exception as exc:
        logger.exception("filing audit: could not start step 4")
        return {"started": False, "why": f"could not start filing: {exc}"}


@ap_bp.route("/api/ap/filing-audit")
@require_role("admin", "finance")
def api_ap_filing_audit():
    """Audit findings (default: open) plus the vendor folder registry."""
    status = flask_request.args.get("status", "open")
    if status not in ("open", "approved", "rejected", "cleared", "resolved", "all"):
        return jsonify({"error": "bad status"}), 400
    try:
        with get_connection("ap") as conn:
            where = "" if status == "all" else "WHERE status = ?"
            params = () if status == "all" else (status,)
            rows = conn.execute(
                "SELECT id, kind, vendor_key, invoice_ids, summary, proposal, evidence, "
                "       status, decided_by, decided_at, created_at, updated_at "
                f"FROM filing_audit_findings {where} "
                "ORDER BY CASE kind WHEN 'unrouted' THEN 0 WHEN 'dismissed_bill' THEN 1 "
                "  WHEN 'review_bill' THEN 2 WHEN 'vendor_split' THEN 3 "
                "  WHEN 'entity_folder' THEN 4 ELSE 5 END, id DESC LIMIT 500",
                params).fetchall()
            counts = conn.execute(
                "SELECT status, count(*) AS n FROM filing_audit_findings GROUP BY status"
            ).fetchall()
            registry = conn.execute(
                "SELECT vendor_key, vendor_name, folder, status, source, decided_by, updated_at "
                "FROM vendor_folder_registry ORDER BY lower(vendor_name)").fetchall()
        def _j(v):
            return json.loads(v) if isinstance(v, str) else (v or {})
        findings = []
        for r in rows:
            d = dict(r)
            d["proposal"], d["evidence"] = _j(d["proposal"]), _j(d["evidence"])
            for k in ("decided_at", "created_at", "updated_at"):
                d[k] = d[k].isoformat() if hasattr(d.get(k), "isoformat") else d.get(k)
            findings.append(d)
        reg = [{**dict(r), "updated_at": r["updated_at"].isoformat()
                if hasattr(r["updated_at"], "isoformat") else r["updated_at"]} for r in registry]
        return jsonify({"findings": findings, "registry": reg,
                        "counts": {r["status"]: r["n"] for r in counts}})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500


@ap_bp.route("/api/ap/filing-audit/<int:finding_id>/decide", methods=["POST"])
@require_role("admin", "finance")
def api_ap_filing_audit_decide(finding_id):
    """Approve or reject one finding. Body: {"decision": "approve"|"reject",
    "folder": "optional corrected folder", "note": "optional"}."""
    data = flask_request.get_json(silent=True) or {}
    decision = data.get("decision")
    if decision not in ("approve", "reject"):
        return jsonify({"error": "decision must be approve or reject"}), 400
    folder = data.get("folder")
    if folder is not None and not isinstance(folder, str):
        return jsonify({"error": "folder must be a string"}), 400
    audit = _audit_module()
    actor = _iap_actor()
    try:
        conn = get_connection("ap")
        try:
            try:
                result = audit.apply_finding(conn, finding_id, decision, actor,
                                             folder=(folder or "").strip() or None,
                                             note=data.get("note"))
            except audit.AuditActionError as exc:
                conn.rollback()
                return jsonify({"ok": False, "error": str(exc)}), 409
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

    if result.get("needs_closeout"):
        result["closeout"] = _start_ap_closeout()
    _invalidate_triage_cache()
    write_audit_event("ap_filing_audit_decide", actor=actor,
                      detail={"finding": finding_id, "decision": decision,
                              "kind": result.get("kind"), "folder": result.get("folder")},
                      ip_address=flask_request.remote_addr)
    return jsonify({"ok": True, **result})

@ap_bp.route("/api/ap/inbox-triage")
@require_role("admin", "finance")
def api_ap_inbox_triage():
    """Return inbox files grouped by vendor folder.

    Response includes both a grouped 'vendors' view (for the accordion UI) and
    the flat 'inbox_only' / 'db_only' lists for backward-compat callers.
    Uses a 30-second server-side cache to avoid scanning Google Drive on every
    page load. Pass ?refresh=1 to force a fresh scan.
    """
    import time
    force_refresh = flask_request.args.get("refresh", "").strip() in ("1", "true")
    # Parse since_days BEFORE the cache lookup — the cache is keyed on it, so
    # Full History (?since_days=0) must never be answered from a 30-day entry.
    try:
        since_days = int(flask_request.args.get("since_days", 0))
    except ValueError:
        since_days = 0

    with _triage_cache_lock:
        now = time.time()
        entry = _triage_cache.get(since_days)
        if not force_refresh and entry and entry["data"] and now < entry["expires_at"]:
            return jsonify(entry["data"])

    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'modules', 'ap-checker', 'scripts'))
        from _common import get_or_default_store, reconcile_inbox
        conn = get_connection("ap")
        inbox_root = _get_ap_inbox_root()

        # Reconcile inbox files vs DB. since_days is also the KPI label; the DB
        # query itself is unconditional (all records).

        # Only the file-vs-DB reconciliation needs Google Drive. When storage is
        # unreachable (no ADC, expired token) still serve the DB-backed view with
        # a storage_error flag, so the triage UI degrades instead of going blank.
        try:
            store = get_or_default_store()
            result = reconcile_inbox(store, inbox_root, conn, since_days=since_days)
        except Exception as exc:
            logger.warning("inbox-triage: storage unavailable (%s) — DB-only view", exc)
            result = {"inbox_only": [], "db_only": [], "matched": 0,
                      "since_days": since_days, "storage_error": str(exc)}
        # reconcile_inbox silently catches its own errors; rollback any aborted
        # transaction so the subsequent SELECT runs on a clean connection.
        try:
            conn.rollback()
        except Exception:
            pass

        # Grouped-by-vendor view from the invoices table
        rows = conn.execute(
            "SELECT id, inbox_path, attachment_filename, vendor_name, vendor_match_score, "
            "status, fetched_at, email_sender, email_subject, "
            "amount_due, due_date, billed_to_llc, invoice_number, description, error_message "
            "FROM invoices "
            f"WHERE status IN {sql_in(TRIAGE_STATUSES)} "
            "AND inbox_path IS NOT NULL "
            "ORDER BY vendor_name, fetched_at DESC"
        ).fetchall()

        # Extract vendor folder name from inbox_path
        # Format: <inbox_root>/<VendorFolder>/<filename>
        inbox_prefix = inbox_root.rstrip("/") + "/"
        vendors_dict: dict = {}
        for row in rows:
            path = row["inbox_path"] or ""
            rel = path[len(inbox_prefix):] if path.startswith(inbox_prefix) else path
            parts = rel.split("/")
            vendor_folder = parts[0] if parts else "Unknown"
            if vendor_folder not in vendors_dict:
                vendors_dict[vendor_folder] = []
            vendors_dict[vendor_folder].append({
                "invoice_id":    row["id"],
                "path":          path,
                "filename":      row["attachment_filename"] or path.split("/")[-1],
                "fetched_at":    row["fetched_at"],
                "status":        row["status"],
                "ai_vendor":     row["vendor_name"],
                "ai_confidence": row["vendor_match_score"],
                "email_sender":  row["email_sender"],
                "email_subject": row["email_subject"],
                "amount_due":    float(row["amount_due"]) if row["amount_due"] is not None else None,
                "due_date":      row["due_date"],
                "llc":           row["billed_to_llc"],
                "invoice_number": row["invoice_number"],
                "description":   row["description"],
                "error_message": row["error_message"],
            })

        vendors = [
            {"vendor": v, "path": f"{inbox_root}/{v}", "pdfs": pdfs}
            for v, pdfs in sorted(vendors_dict.items())
        ]
        result["vendors"] = vendors
        result["inbox_root"] = inbox_root
        result["drive_pdfs_total"] = sum(len(v["pdfs"]) for v in vendors)
        result["db_rows_total"] = len(rows)

        conn.close()

        # Update cache
        with _triage_cache_lock:
            _triage_cache[since_days] = {
                "data": result,
                "expires_at": time.time() + _TRIAGE_CACHE_TTL,
            }

        return jsonify(result)
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/inbox-import", methods=["POST"])
@require_role("admin", "finance")
def api_ap_inbox_import():
    """Create status='fetched' DB records for manually-placed Inbox PDFs.

    Accepts: { "paths": [...], "overwrite": false }
    When overwrite=true, records with terminal status (dismissed/filed/unrouted)
    are reset to fetched with all parsed fields cleared — used when a vendor
    has updated an invoice and placed a new version in the inbox.
    Active-pipeline records (fetched/review/parsed/pending_approval/approved/error)
    are never overwritten regardless of the flag.
    Returns: { "ok": true, "imported": N, "reimported": R, "skipped": M, "ids": [...] }
    """
    data = flask_request.json or {}
    paths = data.get("paths", [])
    overwrite = bool(data.get("overwrite", False))
    if not paths:
        return jsonify({"error": "paths list is required"}), 400

    _TERMINAL = set(TERMINAL_STATUSES)

    inbox_root = _get_ap_inbox_root().rstrip("/")
    conn = get_connection("ap")
    imported_ids = []
    reimported_ids = []
    skipped = 0

    try:
        for path in paths:
            path = path.strip()
            if not path:
                continue

            rel = path[len(inbox_root) + 1:] if path.startswith(inbox_root + "/") else path
            parts = rel.split("/")
            vendor_name = parts[0] if len(parts) > 1 else None
            filename = os.path.basename(path)

            existing = conn.execute(
                "SELECT id, status FROM invoices WHERE inbox_path = %s", (path,)
            ).fetchone()

            if existing:
                ex_id     = existing["id"]     if hasattr(existing, "__getitem__") else existing[0]
                ex_status = existing["status"] if hasattr(existing, "__getitem__") else existing[1]
                if overwrite and ex_status in _TERMINAL:
                    # Reset to fetched, clear all parsed fields so it re-enters
                    # the pipeline. `historical`, `paid_at`, `filed_path` and
                    # `filed_at` are cleared too: a revised bill replacing a
                    # backfilled one kept historical=TRUE and so landed `paid`
                    # again at Step 2, and a stale filed_path made Step 4 treat
                    # the new PDF as already filed. `classification` returns to
                    # NULL so a prior 'duplicate' verdict does not stick, and
                    # the old content hash goes with the old file.
                    conn.execute(
                        """UPDATE invoices SET
                               status='fetched', fetched_at=NOW(),
                               amount_due=NULL, due_date=NULL, billed_to_llc=NULL,
                               invoice_number=NULL, invoice_date=NULL, description=NULL,
                               error_message=NULL, vendor_match_score=NULL,
                               historical=FALSE, paid_at=NULL,
                               filed_path=NULL, filed_at=NULL,
                               classification=NULL, content_sha256=NULL,
                               intake_note=NULL, parsed_at=NULL,
                               vendor_name=%s
                           WHERE id=%s""",
                        (vendor_name, ex_id),
                    )
                    reimported_ids.append(ex_id)
                else:
                    skipped += 1
                continue

            synthetic_msg_id = "manual:" + hashlib.sha1(path.encode()).hexdigest()[:20]
            cur = conn.execute(
                """INSERT INTO invoices
                   (gmail_message_id, inbox_path, attachment_filename, vendor_name, status, fetched_at)
                   VALUES (%s, %s, %s, %s, 'fetched', NOW())
                   RETURNING id""",
                (synthetic_msg_id, path, filename, vendor_name),
            )
            row = cur.fetchone()
            if row:
                imported_ids.append(row["id"] if hasattr(row, "__getitem__") else row[0])

        conn.commit()
    except Exception as exc:
        conn.rollback()
        logger.exception("inbox-import failed")
        return jsonify({"error": str(exc)}), 500
    finally:
        conn.close()

    logger.info("inbox-import: imported=%d reimported=%d skipped=%d",
                len(imported_ids), len(reimported_ids), skipped)
    _invalidate_triage_cache()
    return jsonify({
        "ok": True,
        "imported":   len(imported_ids),
        "reimported": len(reimported_ids),
        "skipped":    skipped,
        "ids":        imported_ids + reimported_ids,
    })

@ap_bp.route("/api/ap/parse", methods=["POST"])
@require_role("admin", "finance")
def api_ap_parse():
    """Run step2_parse for a specific invoice and return extracted fields.

    Body: {"invoice_id": N}
    Returns: {"ok": true, "status": "pending_approval", "vendor_name": ..., "amount_due": ...,
              "due_date": ..., "llc": ..., "invoice_number": ..., "description": ...}

    Only rows in status `fetched` or `error` are parsed (409 otherwise), and the
    call is refused while an ap_checker run is in flight (409) — see the gate
    below. A parse that overruns 25 s returns ok:false and leaves the row
    `fetched` (the child is killed).
    """
    data = flask_request.get_json(silent=True) or {}
    invoice_id = data.get("invoice_id")
    if invoice_id in (None, "", 0):
        return jsonify({"error": "invoice_id required"}), 400
    # A positive integer or its decimal string — nothing else. int() alone
    # accepted JSON `true` as invoice 1 and truncated 231.9 to 231.
    if isinstance(invoice_id, bool) or not (
            isinstance(invoice_id, int)
            or (isinstance(invoice_id, str) and invoice_id.isascii() and invoice_id.isdigit())):
        return jsonify({"error": "invoice_id must be an integer"}), 400
    invoice_id = int(invoice_id)
    if not 0 < invoice_id < 2**31:  # invoices.id is SERIAL (int4)
        return jsonify({"error": "invoice_id out of range"}), 400

    # One AP run at a time. A full run's Step 2 parses the same `fetched` rows,
    # so a manual parse racing it means duplicate Gemini calls and a
    # last-writer-wins UPDATE on the same row. Same guard and message as
    # fetch-mail (_ap_fetch_running_run, bounded at 20 min).
    busy = _ap_fetch_running_run()
    if busy:
        return jsonify({
            "error": "An AP Checker run is in progress — wait for it to finish",
            "run_id": busy.get("id"),
        }), 409

    # Status gate (F4). step2_parse.parse_invoices(invoice_id=N) selects the row
    # REGARDLESS of status, so without this a stray call re-parses a row a human
    # has already checked and overwrites the fields they saw. `fetched` is the
    # normal case; `error` is what Retry leaves after a parse/fetch failure.
    try:
        with get_connection("ap") as conn:
            gate = conn.execute(
                "SELECT status FROM invoices WHERE id = %s", (invoice_id,)
            ).fetchone()
    except Exception as exc:
        return jsonify({"error": f"DB read failed: {exc}"}), 500
    if not gate:
        return jsonify({"error": "Invoice not found"}), 404
    if gate["status"] not in ("fetched", "error"):
        return jsonify({
            "error": f"Invoice #{invoice_id} is '{gate['status']}' — parse is only "
                     "allowed for 'fetched' or 'error' rows",
            "status": gate["status"],
        }), 409

    script = ROOT / "modules" / "ap-checker" / "scripts" / "step2_parse.py"
    if not script.exists():
        return jsonify({"error": "step2_parse.py not found"}), 500

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--invoice-id", str(invoice_id)],
            cwd=str(script.parent.parent),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            # 25 s, not 120: the IAP load balancer in front of the dashboard
            # cuts the whole request at 30 s (infra/gcp/__main__.py,
            # sipp-dashboard-backend timeout_sec=30). At 120 the browser got a
            # 504 while the request kept running server-side and its result was
            # never shown. subprocess.run KILLS the child on timeout, and
            # step2_parse commits only at the very end (save_db), so a killed
            # parse leaves the row `fetched` — nothing is "still parsing".
            timeout=25,
        )
        output = strip_ansi(result.stdout + "\n" + result.stderr).strip()[-2000:]
    except subprocess.TimeoutExpired:
        return jsonify({
            "ok": False,
            # The child was killed before save_db, so the row is unchanged —
            # whatever the gate read (`fetched` or `error`).
            "status": gate["status"],
            "error": "Parse took longer than 25 s and was stopped — the invoice "
                     "is unchanged; it will parse on the next AP run",
        }), 200
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    # Fetch updated row regardless of returncode (script may log warnings but succeed)
    try:
        conn = get_connection("ap")
        row = conn.execute(
            "SELECT status, vendor_name, amount_due, due_date, billed_to_llc, "
            "invoice_number, description, error_message "
            "FROM invoices WHERE id = %s",
            (invoice_id,),
        ).fetchone()
        conn.close()
    except Exception as exc:
        return jsonify({"error": f"DB read failed: {exc}", "output": output}), 500

    if not row:
        return jsonify({"error": "Invoice not found after parse", "output": output}), 404

    status = row["status"]
    if status == "error":
        _invalidate_triage_cache()
        return jsonify({
            "ok": False,
            "status": status,
            "error": row["error_message"] or "Parse failed",
            "output": output,
        }), 200

    _invalidate_triage_cache()
    return jsonify({
        "ok": True,
        "status": status,
        "vendor_name":    row["vendor_name"],
        "amount_due":     float(row["amount_due"]) if row["amount_due"] is not None else None,
        "due_date":       row["due_date"],
        "llc":            row["billed_to_llc"],
        "invoice_number": row["invoice_number"],
        "description":    row["description"],
        "output":         output,
    })

@ap_bp.route("/api/ap/invoice/<int:invoice_id>/manual-entry", methods=["POST"])
@require_role("admin", "finance")
def api_ap_manual_entry(invoice_id):
    """Set invoice fields manually and advance to pending_approval.

    Body: { vendor_name, amount_due, billed_to_llc, invoice_number?, due_date?, description? }
    Returns: { "ok": true }
    """
    data = flask_request.get_json() or {}
    vendor_name    = (data.get("vendor_name")    or "").strip()
    billed_to_llc  = (data.get("billed_to_llc")  or "").strip()
    amount_due     = data.get("amount_due")
    invoice_number = (data.get("invoice_number") or "").strip() or None
    due_date       = (data.get("due_date")        or "").strip() or None
    description    = (data.get("description")    or "").strip() or None

    if not vendor_name or amount_due is None or not billed_to_llc:
        return jsonify({"error": "vendor_name, amount_due and billed_to_llc are required"}), 400
    try:
        amount_due = float(amount_due)
    except (TypeError, ValueError):
        return jsonify({"error": "amount_due must be a number"}), 400

    conn = get_connection("ap")
    try:
        conn.execute(
            """UPDATE invoices SET
                   vendor_name=%s, amount_due=%s, billed_to_llc=%s,
                   invoice_number=%s, due_date=%s, description=%s,
                   status='pending_approval', error_message=NULL, parsed_at=NOW()
               WHERE id=%s AND status IN """ + sql_in(TRIAGE_STATUSES),
            (vendor_name, amount_due, billed_to_llc,
             invoice_number, due_date, description, invoice_id),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        logger.exception("manual-entry failed for invoice %s", invoice_id)
        return jsonify({"error": str(exc)}), 500
    finally:
        conn.close()

    _invalidate_triage_cache()
    return jsonify({"ok": True})

@ap_bp.route("/api/ap/inbox-rescan", methods=["POST"])
@require_role("admin", "finance")
def api_ap_inbox_rescan():
    """Re-classify a specific inbox file through the AI classifier."""
    busy = _ap_fetch_running_run()
    if busy:
        return jsonify({"error": "An AP Checker run is in progress — wait for it to finish",
                        "run_id": busy.get("id")}), 409
    data = flask_request.json or {}
    file_path = data.get("path")
    if not file_path:
        return jsonify({"error": "path is required"}), 400
    # Read-only, but it downloads and classifies whatever path it is given —
    # keep it to the inbox like every other triage route.
    file_path = _ap_inbox_safe_path(file_path, _get_ap_inbox_root())
    if file_path is None:
        return jsonify({"error": "path is outside the AP inbox"}), 400
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'modules', 'ap-checker', 'scripts'))
        from _common import get_or_default_store
        from step1_fetch import classify_pdf
        store = get_or_default_store()
        tmp = store.download_to_temp(file_path)
        try:
            with open(tmp, "rb") as fh:
                pdf_bytes = fh.read()
            status, classification, reason = classify_pdf(pdf_bytes, os.path.basename(file_path))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return jsonify({"ok": True, "classification": classification, "reason": reason})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/invoice/<int:invoice_id>", methods=["DELETE"])
@require_role("admin", "finance")
def api_ap_invoice_delete(invoice_id):
    """Mark a single invoice row `deleted` (hidden from Inbox Triage and AP Invoices; never removed)."""
    busy = _ap_fetch_running_run()
    if busy:
        return jsonify({"error": "An AP Checker run is in progress — wait for it to finish",
                        "run_id": busy.get("id")}), 409
    try:
        with get_connection("ap") as conn:
            row = conn.execute(
                "SELECT status, filed_path, gmail_message_id, vendor_name, invoice_number "
                "FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
            if row is None:
                return jsonify({"ok": True, "deleted_id": invoice_id, "note": "already gone"})
            # A filed or paid row IS the AP ledger entry for a bill that was
            # settled. The 2026-10-13/14 "Delete all missing" cleanup erased
            # ~219 rows this way and left ap_db with no record of 45 invoices
            # it had ingested. Dismiss hides a row; delete is for orphans only.
            if row["status"] in ("filed", "paid") or row["filed_path"]:
                return jsonify({"error": f"invoice #{invoice_id} is {row['status']} with a filed "
                                         "PDF — it is a ledger record. Dismiss it instead."}), 409
            conn.execute(
                "INSERT INTO ap_scan_log (gmail_message_id, result, notes) VALUES (?,?,?)",
                (row["gmail_message_id"] or f"invoice:{invoice_id}", "deleted",
                 f"row #{invoice_id} ({row['vendor_name'] or '?'} {row['invoice_number'] or ''}) "
                 f"marked deleted via dashboard; status was {row['status']}"))
            # A status, not a DELETE. The row keeps its gmail_message_id, so the
            # dedup guards still see it and the message is never re-ingested
            # by accident — and the history of what was received stays whole.
            conn.execute(
                "UPDATE invoices SET status = 'deleted', "
                "error_message = COALESCE(error_message || ' | ', '') || ?, "
                "updated_at = NOW() WHERE id = ?",
                (f"deleted via dashboard (was {row['status']})", invoice_id))
        # The seven-times-clicked-row bug: the row was gone from the DB after
        # the first DELETE, but /api/ap/inbox-triage served it back from the
        # 300 s cache, so it stayed on screen.
        _invalidate_triage_cache()
        return jsonify({"ok": True, "deleted_id": invoice_id})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/vendor-map")
@require_role("admin", "finance")
def api_ap_vendor_map_get():
    """Return the vendor_map dict from vendor-map.json."""
    try:
        if not VENDOR_MAP_PATH.exists():
            # Unconfigured tenant (no config/local/) — an empty map, not a 500.
            return jsonify({"ok": True, "vendor_map": {}, "meta": {}})
        with open(VENDOR_MAP_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return jsonify({"ok": True, "vendor_map": data.get("vendor_map", {}),
                        "meta": {k: v for k, v in data.items() if k != "vendor_map"}})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/vendor-map", methods=["POST"])
@require_role("admin")
def api_ap_vendor_map_save():
    """Overwrite the vendor_map section; preserve metadata keys."""
    try:
        payload = flask_request.json or {}
        new_map = payload.get("vendor_map")
        if not isinstance(new_map, dict):
            return jsonify({"error": "vendor_map must be a JSON object"}), 400
        current = {}
        if VENDOR_MAP_PATH.exists():
            with open(VENDOR_MAP_PATH, encoding="utf-8") as f:
                current = json.load(f)
        current["vendor_map"] = new_map
        VENDOR_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(VENDOR_MAP_PATH, "w", encoding="utf-8") as f:
            json.dump(current, f, indent=2, ensure_ascii=False)
        # The vendor map drives folder suggestions in the triage view.
        _invalidate_triage_cache()
        # On Cloud Run the file above is this container's disk; mirror it to
        # the config bucket or the edit is gone on the next restart.
        from core.durable_config import persist
        try:
            stored = persist(VENDOR_MAP_PATH, current)
        except Exception as exc:  # noqa: BLE001
            logger.exception("vendor map saved locally but NOT durably")
            return jsonify({"ok": False, "count": len(new_map),
                            "error": "Saved for this session only — could not write the "
                                     f"durable copy ({type(exc).__name__}). It will be lost "
                                     "on the next restart; retry."}), 502
        return jsonify({"ok": True, "count": len(new_map), "stored": stored})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/inbox-suggest-vendor", methods=["POST"])
@require_role("admin", "finance")
def api_ap_inbox_suggest_vendor():
    """Use AI to suggest a vendor name for an inbox file."""
    data = flask_request.json or {}
    file_path = data.get("path")
    sender = data.get("sender", "")
    subject = data.get("subject", "")
    if not file_path:
        return jsonify({"error": "path is required"}), 400
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'modules', 'ap-checker', 'scripts'))
        from _common import (get_or_default_store, extract_pdf_text,
                             identify_vendor_for_intake, match_vendor_folder)
        store = get_or_default_store()
        tmp = store.download_to_temp(file_path)
        pdf_text = extract_pdf_text(str(tmp))
        vendor, confidence = identify_vendor_for_intake(sender, subject, pdf_text=pdf_text)
        # Resolve to an EXISTING inbox folder so the UI never proposes a new one.
        inbox_root = _get_ap_inbox_root()
        folder, folder_conf, reason = match_vendor_folder(
            store, inbox_root, vendor, subject=subject, pdf_text=pdf_text)
        if os.path.exists(str(tmp)):
            os.unlink(str(tmp))
        return jsonify({"ok": True, "vendor": vendor, "confidence": confidence,
                        "folder": folder, "folder_confidence": folder_conf,
                        "folder_reason": reason})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/inbox-bulk-suggest", methods=["POST"])
@require_role("admin", "finance")
def api_ap_inbox_bulk_suggest():
    """Suggest vendors for multiple inbox files at once."""
    data = flask_request.json or {}
    files = data.get("files", [])
    if not files:
        return jsonify({"error": "files list is required"}), 400
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'modules', 'ap-checker', 'scripts'))
        from _common import (get_or_default_store, extract_pdf_text,
                             identify_vendor_for_intake, match_vendor_folder,
                             list_vendor_folders)
        store = get_or_default_store()
        inbox_root = _get_ap_inbox_root()
        folders = list_vendor_folders(store, inbox_root)   # list once for the batch
        results = []
        for f in files[:20]:  # Cap at 20 to avoid rate limits
            try:
                tmp = store.download_to_temp(f)
                pdf_text = extract_pdf_text(str(tmp))
                vendor, confidence = identify_vendor_for_intake("", f, pdf_text=pdf_text)
                folder, folder_conf, reason = match_vendor_folder(
                    store, inbox_root, vendor, subject=f, pdf_text=pdf_text, folders=folders)
                if os.path.exists(str(tmp)):
                    os.unlink(str(tmp))
                results.append({"path": f, "vendor": vendor, "confidence": confidence,
                                "folder": folder, "folder_confidence": folder_conf,
                                "folder_reason": reason})
            except Exception as exc:
                results.append({"path": f, "error": str(exc)})
        return jsonify({"ok": True, "suggestions": results})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

# ── Inbox path validation + batch trash (Part C) ──────────────────────────────
# Trash All used to be one HTTP request per file, strictly sequential, in the
# browser tab: 155 files meant 155 requests, each rebuilding the storage
# provider and re-resolving the source folder (~3 s of setup per file), no
# progress, and a reload left a half-trashed folder that looked untouched.
# Worse, the route moved ANY path the caller sent — including filed invoices
# under Invoices/<vendor>/ — because nothing checked it was in the inbox.
#
# 10 per request, not 25: a Drive move costs ~0.65 s (file-id lookup ~0.41 s +
# the update call, measured read-only against the production inbox
# 2026-10-13), so 25 projected to ~18-25 s per chunk — over the 15 s target and
# close to the 30 s load-balancer cut. Keep AP_TRASH_BATCH in dashboard.html in
# step.
_AP_TRASH_MAX_BATCH = 10

# Statuses whose PDF must NOT be trashed: the row is still in the pipeline.
_LIVE_AP_STATUSES = {"fetched", "error", "parsed", "pending_approval", "approved"}


def _ap_inbox_safe_path(source_path: str, inbox_root: str) -> str | None:
    """The provider-relative path if it is safely inside the AP inbox, else None.

    Rejects a path outside the inbox root, one already under `<inbox>/_Trash`
    (any casing — never act on something trash-like), an absolute path, any
    `..` segment, and leading/trailing whitespace. Whitespace is REJECTED, not
    stripped: stripping made a request for "x.pdf " act on "x.pdf", a different
    Drive object than the one named.

    The bare root is allowed — it is a valid move DESTINATION. Sources go
    through _ap_trash_source_error as well, which refuses the root and folders.
    """
    if not source_path or not isinstance(source_path, str):
        return None
    root = inbox_root.rstrip("/")
    p = source_path.replace("\\", "/")
    if not p or p != p.strip() or p.startswith("/"):
        return None
    parts = [seg for seg in p.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in parts):
        return None
    p = "/".join(parts)
    if p != root and not p.startswith(root + "/"):
        return None
    rest = p[len(root):].lstrip("/")
    if rest.split("/", 1)[0].lower() == "_trash":
        return None
    return p


def _ap_trash_source_errors(store, rels: dict, inbox_root: str) -> dict:
    """{index: error} for validated paths that are not FILES.

    A trash source must be a file below the inbox. The bare root and a folder
    pass _ap_inbox_safe_path (they are valid move destinations), and handing one
    to store.move either moves a whole folder (backends that support it) or —
    on Google Drive, whose file lookup excludes folders — raises
    FileNotFoundError, which the batch would then report as `already_gone`
    for a move that never happened. One list_folders call per distinct parent;
    a listing failure fails those items closed.
    """
    root = inbox_root.rstrip("/")
    errors, by_parent = {}, {}
    for i, rel in rels.items():
        if rel == root:
            errors[i] = "the inbox root cannot be trashed"
            continue
        parent, _, name = rel.rpartition("/")
        by_parent.setdefault(parent, []).append((i, name))
    for parent, items in by_parent.items():
        try:
            folders = {f["name"] for f in store.list_folders(parent)}
        except Exception:
            logger.exception("AP trash: could not list %s", parent)
            for i, _name in items:
                errors[i] = "could not verify the path is a file"
            continue
        for i, name in items:
            if name in folders:
                errors[i] = "is a folder, not a file"
    return errors


def _ap_trash_batch(sources: list, inbox_root: str) -> list[dict]:
    """Move each validated path to `<inbox>/_Trash`, honouring the pipeline guard.

    One item's failure never stops the rest. A `review` row is trashed AND set
    `dismissed` in the same request, so the Review queue never shows a row whose
    PDF is gone. `error_message` is PRESERVED (it carries the classification
    rationale). Returns per-item dicts in the order given.
    """
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                    '..', 'modules', 'ap-checker', 'scripts'))
    from _common import get_or_default_store
    store = get_or_default_store()
    trash_folder = inbox_root.rstrip("/") + "/_Trash"

    validated = {}
    results = []
    for i, src in enumerate(sources):
        rel = _ap_inbox_safe_path(src, inbox_root)
        results.append({"source": src, "ok": False,
                        "error": "path is outside the AP inbox"})
        if rel is not None:
            validated[i] = rel

    for i, err in _ap_trash_source_errors(store, validated, inbox_root).items():
        results[i] = {"source": sources[i], "ok": False, "error": err}
        validated.pop(i)

    if not validated:
        return results

    # ONE lookup for the whole batch: which of these paths belong to a live row?
    rows_by_path = {}
    try:
        with get_connection("ap") as conn:
            rows = conn.execute(
                "SELECT id, status, inbox_path FROM invoices WHERE inbox_path = ANY(?)",
                (list(validated.values()),),
            ).fetchall()
        for r in rows:
            rows_by_path[r["inbox_path"]] = (r["id"], r["status"])
    except Exception:
        logger.exception("AP trash: pipeline lookup failed")
        for i in validated:
            results[i] = {"source": sources[i], "ok": False,
                          "error": "pipeline check failed"}
        return results

    to_trash = []           # (index, rel)
    review_paths = []       # (index, rel, row_id)
    for i, rel in validated.items():
        row = rows_by_path.get(rel)
        if row and row[1] in _LIVE_AP_STATUSES:
            results[i] = {
                "source": sources[i], "ok": False,
                "error": f"live AP invoice #{row[0]} ({row[1]}) — dismiss it first",
            }
            continue
        to_trash.append((i, rel))
        if row and row[1] == "review":
            review_paths.append((i, rel, row[0]))

    if to_trash:
        try:
            store.makedirs(trash_folder)
        except Exception as exc:
            logger.exception("AP trash: makedirs failed")
            for i, _rel in to_trash:
                results[i] = {"source": sources[i], "ok": False,
                              "error": f"trash folder unavailable: {exc}"}
            to_trash = []

    for i, rel in to_trash:
        try:
            results[i] = {"source": sources[i], "ok": True,
                          "new_path": store.move(rel, trash_folder)}
        except FileNotFoundError:
            # Already gone: a re-run after an interruption is idempotent, and a
            # stale page does not report a failure for a file it no longer has.
            results[i] = {"source": sources[i], "ok": True, "already_gone": True}
        except Exception as exc:
            logger.exception("AP trash: move failed for %s", rel)
            results[i] = {"source": sources[i], "ok": False, "error": str(exc)[:200]}

    moved_ok = {i for i, _rel in to_trash if results[i].get("ok")}
    dismiss_ids = [rid for (i, _rel, rid) in review_paths if i in moved_ok]
    if dismiss_ids:
        try:
            with get_connection("ap") as conn:
                conn.execute("UPDATE invoices SET status='dismissed' WHERE id = ANY(?)",
                             (dismiss_ids,))
        except Exception:
            logger.exception("AP trash: could not dismiss review rows")

    return results


@ap_bp.route("/api/ap/inbox-move", methods=["POST"])
@require_role("admin", "finance")
def api_ap_inbox_move():
    """Move a file within the Inbox (e.g., from _Review to a vendor folder).

    Both paths are validated against the inbox root — the route used to move ANY
    `source` the caller sent, including filed invoices under Invoices/<vendor>/.
    """
    busy = _ap_fetch_running_run()
    if busy:
        return jsonify({"error": "An AP Checker run is in progress — wait for it to finish",
                        "run_id": busy.get("id")}), 409
    data = flask_request.json or {}
    source_path = data.get("source")
    dest_folder = data.get("dest_folder")
    if not source_path or not dest_folder:
        return jsonify({"error": "source and dest_folder are required"}), 400
    inbox_root = _get_ap_inbox_root()
    safe_source = _ap_inbox_safe_path(source_path, inbox_root)
    if safe_source is None:
        return jsonify({"error": "source is outside the AP inbox"}), 400
    safe_dest = _ap_inbox_safe_path(dest_folder, inbox_root)
    if safe_dest is None:
        return jsonify({"error": "dest_folder is outside the AP inbox"}), 400
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'modules', 'ap-checker', 'scripts'))
        from _common import get_or_default_store, safe_filename, relocate_inbox_file
        store = get_or_default_store()
        actor = _iap_actor()
        filename = os.path.basename(safe_source)
        dest_path = f"{safe_dest}/{safe_filename(filename)}"
        store.makedirs(safe_dest)
        # Move AND repoint invoices.inbox_path: the row used to keep the old
        # path, so Step 2 failed with "file not found" on a file that was there.
        with get_connection("ap") as conn:
            new_path = relocate_inbox_file(conn, store, safe_source, safe_dest)
        # Audit log
        try:
            with get_connection("ap") as conn:
                conn.execute(
                    "INSERT INTO ap_triage_log (action, file_path, dest_path, performed_by) VALUES ('move', ?, ?, ?)",
                    (safe_source, dest_path, actor),
                )
        except Exception:
            pass
        _invalidate_triage_cache()
        return jsonify({"ok": True, "new_path": new_path})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/inbox-trash-batch", methods=["POST"])
@require_role("admin", "finance")
def api_ap_inbox_trash_batch():
    """Move SEVERAL inbox files to <inbox>/_Trash in one request.

    Body: {"sources": [path, ...]}. The client chunks (see _AP_TRASH_MAX_BATCH),
    so each request stays well under the 30 s load-balancer ceiling. One item's
    failure never stops the rest; the per-item results say what happened.
    """
    busy = _ap_fetch_running_run()
    if busy:
        return jsonify({"error": "An AP Checker run is in progress — wait for it to finish",
                        "run_id": busy.get("id")}), 409
    data = flask_request.json or {}
    sources = data.get("sources")
    if not isinstance(sources, list) or not sources:
        return jsonify({"error": "sources must be a non-empty list"}), 400
    if len(sources) > _AP_TRASH_MAX_BATCH:
        return jsonify({"error": f"at most {_AP_TRASH_MAX_BATCH} paths per request"}), 400
    results = _ap_trash_batch(sources, _get_ap_inbox_root())
    _invalidate_triage_cache()
    return jsonify({
        "ok": True,
        "results": results,
        "trashed": sum(1 for r in results if r.get("ok")),
        "failed": sum(1 for r in results if not r.get("ok")),
    })


@ap_bp.route("/api/ap/inbox-trash", methods=["POST"])
@require_role("admin", "finance")
def api_ap_inbox_trash():
    """Move ONE inbox file to <inbox>/_Trash.

    A thin wrapper over _ap_trash_batch so the path-validation and
    live-pipeline rules cannot drift between the single and batch routes.
    """
    busy = _ap_fetch_running_run()
    if busy:
        return jsonify({"error": "An AP Checker run is in progress — wait for it to finish",
                        "run_id": busy.get("id")}), 409
    data = flask_request.json or {}
    source_path = data.get("source")
    if not source_path:
        return jsonify({"error": "source required"}), 400
    item = _ap_trash_batch([source_path], _get_ap_inbox_root())[0]
    _invalidate_triage_cache()
    if not item.get("ok"):
        # 200 + ok:false, matching the client's existing error path.
        return jsonify({"ok": False, "error": item.get("error") or "Trash failed"})
    return jsonify({"ok": True, "new_path": item.get("new_path"),
                    "already_gone": item.get("already_gone", False)})

@ap_bp.route("/api/ap/inbox-rename-folder", methods=["POST"])
@require_role("admin", "finance")
def api_ap_inbox_rename_folder():
    """Rename a folder in the Inbox (e.g., fix a misspelled vendor name)."""
    busy = _ap_fetch_running_run()
    if busy:
        return jsonify({"error": "An AP Checker run is in progress — wait for it to finish",
                        "run_id": busy.get("id")}), 409
    data = flask_request.json or {}
    old_name = data.get("old_name")
    new_name = data.get("new_name")
    inbox_root = _get_ap_inbox_root()  # always from server config, never from client
    if not old_name or not new_name:
        return jsonify({"error": "old_name and new_name are required"}), 400

    # old_name/new_name are FOLDER NAMES, not paths. Without this a caller could
    # pass old_name="../../.." and move files outside the inbox: old_path was
    # built by raw interpolation and only new_name went through safe_filename.
    def _bad_segment(name):
        return ("/" in name or "\\" in name or name in (".", "..")
                or ".." in name or name.strip() != name)

    if _bad_segment(old_name) or _bad_segment(new_name):
        return jsonify({"error": "folder names must be single path segments"}), 400
    if _ap_inbox_safe_path(f"{inbox_root}/{old_name}", inbox_root) is None:
        return jsonify({"error": "old_name is outside the AP inbox"}), 400
    try:
        actor = _iap_actor()
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), '..', 'modules', 'ap-checker', 'scripts'))
        from _common import get_or_default_store, safe_filename, relocate_inbox_file
        store = get_or_default_store()
        old_path = f"{inbox_root}/{old_name}"
        new_path = f"{inbox_root}/{safe_filename(new_name)}"
        # Move all files from old folder to new
        files = store.list_files(old_path)
        moved = 0
        for f in files:
            src = f if isinstance(f, str) else f["path"]
            # One commit per file, so a failure part-way keeps the rows of the
            # files that DID move pointing at their new location.
            with get_connection("ap") as conn:
                relocate_inbox_file(conn, store, src, new_path)
            moved += 1
        # Audit log
        try:
            with get_connection("ap") as conn:
                conn.execute(
                    "INSERT INTO ap_triage_log (action, old_name, new_name, performed_by) VALUES ('rename_folder', ?, ?, ?)",
                    (old_name, new_name, actor),
                )
        except Exception:
            pass
        _invalidate_triage_cache()
        return jsonify({"ok": True, "moved_files": moved, "new_folder": new_path})
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@ap_bp.route("/api/ap/po-register", methods=["GET"])
@require_role("finance", "admin")
def api_ap_po_register():
    """E2 — purchase-order register."""
    try:
        with get_connection("ap") as conn:
            rows = conn.execute(
                "SELECT * FROM po_register ORDER BY created_at DESC LIMIT 500"
            ).fetchall()
            return jsonify([dict(r) for r in rows])
    except Exception:
        logger.exception("po register list failed")
        return jsonify([])

@ap_bp.route("/api/ap/po-register", methods=["POST"])
@require_role("finance", "admin")
def api_ap_po_register_post():
    """E2 — create a purchase order."""
    try:
        data = flask_request.get_json(force=True) or {}
        po_number = (data.get("po_number") or "").strip()
        if not po_number:
            return jsonify({"error": "po_number required"}), 400
        with get_connection("ap") as conn:
            conn.execute(
                "INSERT INTO po_register (po_number, vendor_name, project_co, description, amount, status) "
                "VALUES (?, ?, ?, ?, ?, COALESCE(?, 'open')) "
                "ON CONFLICT (po_number) DO UPDATE SET vendor_name=EXCLUDED.vendor_name, "
                "project_co=EXCLUDED.project_co, description=EXCLUDED.description, "
                "amount=EXCLUDED.amount, updated_at=NOW()",
                (po_number, data.get("vendor_name"), data.get("project_co"),
                 data.get("description"), data.get("amount"), data.get("status")),
            )
        logger.info("po_register upsert", po_number=po_number, actor=_iap_actor())
        return jsonify({"status": "saved"}), 201
    except Exception as e:
        logger.exception("po register post failed")
        return jsonify({"error": str(e)}), 500

@ap_bp.route("/api/ap/match-status", methods=["GET"])
@require_role("finance", "admin")
def api_ap_match_status():
    """E2 — invoices with 3-way PO match state + variance."""
    try:
        with get_connection("ap") as conn:
            rows = conn.execute(
                "SELECT m.*, p.po_number, p.amount AS po_amount, p.vendor_name "
                "FROM po_match m LEFT JOIN po_register p ON m.po_id = p.po_id "
                "ORDER BY m.matched_at DESC LIMIT 500"
            ).fetchall()
            return jsonify([dict(r) for r in rows])
    except Exception:
        logger.exception("match status list failed")
        return jsonify([])
