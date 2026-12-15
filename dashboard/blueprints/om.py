"""om blueprint — routes extracted from dashboard/app.py."""
from flask import Blueprint
import json
import os
import subprocess
import sys
from core.auth import ACCESS_PORTFOLIO, require_role
from core.config_loader import get_config
from core.geo_clustering import compute_geo_clusters, get_cluster_summary, load_sites
from contextlib import contextmanager
from datetime import datetime
from db.connection import get_connection
from flask import jsonify, request as flask_request
from dashboard.scope import (
    _ae_site_visible,
    _caller_scope_llcs,
    _incident_in_scope,
    _llc_in_scope,
    _pf_filter,
    _request_scope_llcs,
    _site_visible,
    _storage_visible,
)
from dashboard.state import (
    ROOT,
    _iap_actor,
    _parse_dt,
    logger,
    request,
)

om_bp = Blueprint("om", __name__)

#: What a caller is told about a ticket outside their portfolios: the same 404
#: as a ticket that does not exist, so the answer confirms nothing.
_TICKET_NOT_FOUND = ({"error": "incident not found"}, 404)


def _ticket_denied(conn, incident_id):
    """A (payload, status) refusal when the caller may not touch this ticket,
    else None. Every O&M action route calls it before reading or writing."""
    if _incident_in_scope(conn, incident_id):
        return None
    return jsonify(_TICKET_NOT_FOUND[0]), _TICKET_NOT_FOUND[1]


@om_bp.route("/api/om/agent/proposals", methods=["GET"])
@require_role("admin", "field_ops", access=ACCESS_PORTFOLIO)
def api_om_agent_proposals():
    """Agent proposals for the console: pending (a human must decide) + shadow."""
    status_filter = flask_request.args.get("status", "pending")
    incident_id = flask_request.args.get("incident_id", type=int)
    allowed = {"pending", "shadow", "approving", "rejected", "executed",
               "failed", "blocked"}
    if status_filter not in allowed:
        return jsonify({"error": f"status must be one of {sorted(allowed)}"}), 400

    sql = (
        "SELECT p.proposal_id, p.incident_id, p.action, p.args, p.rationale, "
        "       p.evidence_refs, p.confidence, p.mode, p.status, p.blocked_reason, "
        "       p.decided_by, p.decided_at, p.executed_at, p.created_at, "
        "       p.edited_args, "
        # What a person actually did on this ticket after the agent spoke: the
        # shadow log's whole point is "would have done X / did Y".
        "       (SELECT string_agg(d.action || ' ' || to_char(d.sent_at, 'MM-DD'), "
        "                          ', ' ORDER BY d.sent_at) "
        "          FROM dispatch_log d WHERE d.incident_id = p.incident_id "
        "           AND d.sent_at >= p.created_at) AS actual, "
        "       i.ae_site_name, i.ae_inverter_name, i.priority, i.status AS ticket_status, "
        "       s.project_co "
        "  FROM agent_proposals p JOIN incident_tracker i "
        "    ON i.incident_id = p.incident_id "
        "  LEFT JOIN site_registry s ON s.site_id = i.site_id "
        " WHERE p.status = ?")
    params = [status_filter]
    if incident_id:
        sql += " AND p.incident_id = ?"
        params.append(incident_id)
    sql += " ORDER BY p.created_at DESC LIMIT 300"

    with get_connection("om") as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    # A proposal belongs to its ticket's portfolio. A ticket with no site has
    # no portfolio and is listed for full-scope callers only (_pf_filter drops
    # a NULL project_co when a scope is in force).
    return jsonify({"proposals": _pf_filter(rows)})


@om_bp.route("/api/om/agent/proposals/<int:proposal_id>/decide", methods=["POST"])
@require_role("admin", access=ACCESS_PORTFOLIO)
def api_om_agent_decide(proposal_id: int):
    """Approve or reject a proposal. Approve runs the SAME executor, re-checked."""
    body = flask_request.get_json(silent=True) or {}
    decision = (body.get("decision") or "").strip().lower()
    if decision not in ("approve", "reject"):
        return jsonify({"error": "decision must be approve or reject"}), 400

    from core.om_agent import config as agent_config
    from core.om_agent import executor as agent_executor
    from core.om_case.case_file import Connections, build_case_file

    actor = _iap_actor() or "dashboard"
    raw_edit = body.get("edited_args")
    if raw_edit is not None and not isinstance(raw_edit, dict):
        # The executor reads edited_args as the action's argument object.
        return jsonify({"error": "edited_args must be a JSON object"}), 400
    edited = json.dumps(raw_edit) if raw_edit else None
    with get_connection("om") as conn:
        # Approving or rejecting is an action ON the ticket: the caller must
        # hold admin on the ticket's portfolio. Checked before the claim, so a
        # refused caller changes nothing.
        owner = conn.execute(
            "SELECT incident_id FROM agent_proposals WHERE proposal_id = ?",
            (proposal_id,)).fetchone()
        if owner is None or not _incident_in_scope(conn, owner["incident_id"]):
            return jsonify({"error": "proposal not found"}), 404
        # CLAIM the row atomically. Two concurrent approvals used to both read
        # "pending" and both execute; only the UPDATE that wins may proceed.
        if decision == "reject":
            claimed = conn.execute(
                "UPDATE agent_proposals SET status = 'rejected', decided_by = ?, "
                "       decided_at = NOW(), edited_args = ?::jsonb "
                " WHERE proposal_id = ? AND status = 'pending' RETURNING proposal_id",
                (actor, edited, proposal_id)).fetchone()
            conn.commit()
            if claimed is None:
                return _not_pending(conn, proposal_id)
            return jsonify({"proposal_id": proposal_id, "status": "rejected"})

        row = conn.execute(
            "UPDATE agent_proposals SET status = 'approving', decided_by = ?, "
            "       decided_at = NOW(), edited_args = ?::jsonb "
            " WHERE proposal_id = ? AND status = 'pending' RETURNING *",
            (actor, edited, proposal_id)).fetchone()
        conn.commit()
        if row is None:
            return _not_pending(conn, proposal_id)
        row = dict(row)

        provider = _agent_mail_provider()
        with _ap_connection() as ap:
            try:
                case = build_case_file(
                    row["incident_id"],
                    conns=Connections(om=conn, ap=ap, office_manager=None),
                    mail=provider)
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                conn.execute("UPDATE agent_proposals SET status = 'pending' "
                             "WHERE proposal_id = ? AND status = 'approving'",
                             (proposal_id,))
                conn.commit()
                return jsonify({"error": f"case unavailable: {exc}"}), 503

            # The executor re-runs the policy NOW, so a case that moved on is
            # blocked. Anything that escapes it must not strand the row in
            # 'approving' (no screen lists a row that is stuck mid-approval).
            try:
                outcome = agent_executor.execute_approved(
                    conn, proposal_row=row, case=case,
                    provider=provider, config=agent_config())
            except Exception as exc:  # noqa: BLE001
                logger.exception("agent approve crashed for proposal %s", proposal_id)
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                error = f"{type(exc).__name__}: {exc}"
                conn.execute(
                    "UPDATE agent_proposals SET status = 'failed', "
                    "       result = ?::jsonb WHERE proposal_id = ? "
                    "   AND status = 'approving'",
                    (json.dumps({"error": error}), proposal_id))
                conn.commit()
                outcome = {"proposal_id": proposal_id, "status": "failed",
                           "error": error}
    code = 200 if outcome.get("status") == "executed" else 409
    return jsonify(outcome), code


def _not_pending(conn, proposal_id: int):
    row = conn.execute("SELECT status FROM agent_proposals WHERE proposal_id = ?",
                       (proposal_id,)).fetchone()
    if row is None:
        return jsonify({"error": "proposal not found"}), 404
    return jsonify({"error": f"proposal is {row['status']}, not pending",
                    "status": row["status"]}), 409


def _agent_mail_provider():
    """The O&M mail provider for agent drafts; None when unavailable (the
    executor then records the draft action as failed, never silently skips)."""
    try:
        from core.providers.mail.factory import get_mail_provider
        return get_mail_provider(purpose="om")
    except Exception:  # noqa: BLE001
        return None


@contextmanager
def _ap_connection():
    """An AP connection for the case file, ALWAYS returned to the pool.

    It used to be a bare ``get_connection("ap")`` that nothing closed. The
    dashboard pool holds five connections per database, so five Case views
    exhausted it and every AP screen in the process then failed with
    ``PoolError: connection pool exhausted``. Yields None when AP is
    unreachable (the case records the missing section as a fact).
    """
    conn = None
    try:
        conn = get_connection("ap")
    except Exception:  # noqa: BLE001
        conn = None
    try:
        yield conn
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


@om_bp.route("/api/om/agent/case/<int:incident_id>", methods=["GET"])
@require_role("admin", "field_ops", access=ACCESS_PORTFOLIO)
def api_om_agent_case(incident_id: int):
    """The rendered case file the agent read."""
    from core.om_case.case_file import Connections, build_case_file, render

    with get_connection("om") as conn, _ap_connection() as ap:
        denied = _ticket_denied(conn, incident_id)
        if denied:
            return denied
        try:
            case = build_case_file(incident_id, conns=Connections(om=conn, ap=ap),
                                   mail=_agent_mail_provider())
        except LookupError:
            return jsonify({"error": "incident not found"}), 404
    return jsonify({"incident_id": incident_id,
                    "thread_status": case.thread_status,
                    "facts": case.facts,
                    "rendered": render(case)})


#: A queued manual run whose worker has not started after this is reported as
#: "never started" and no longer blocks a new request (a Cloud Run job start is
#: normally well under a minute).
QUEUE_TIMEOUT_MINUTES = 10


@om_bp.route("/api/om/agent/run", methods=["POST"])
@require_role("admin", "field_ops", access=ACCESS_PORTFOLIO)
def api_om_agent_run():
    """Ask the agent to look at one ticket now — ASYNCHRONOUSLY.

    A run is up to seven model calls plus a mail-thread read; synchronously it
    ran past the load balancer's 30 s cut and the result was never shown. The
    route records a ``queued`` run, hands it to a worker (a Cloud Run job in
    the cloud, a background subprocess locally — the same dispatch as AP
    "Fetch from email") and returns 202. The page polls
    ``/api/om/agent/run/status`` for the run's own row.
    """
    body = flask_request.get_json(silent=True) or {}
    try:
        incident_id = int(body.get("incident_id"))
        if incident_id <= 0 or isinstance(body.get("incident_id"), bool):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "incident_id must be a positive integer"}), 400

    if _caller_scope_llcs() is not None:
        with get_connection("om") as conn:
            denied = _ticket_denied(conn, incident_id)
        if denied:
            return denied
    payload, code = launch_case_agent_run(incident_id, _iap_actor() or "dashboard")
    return jsonify(payload), code


def launch_case_agent_run(incident_id: int, actor: str) -> tuple[dict, int]:
    """Queue and dispatch one manual case-agent run. Returns (payload, status).

    Shared by the Ask-agent button and the orchestrator's ``run_case_agent``
    action (core/orchestrator/executor.py receives it as a launcher), so both
    get the same in-flight guard, queued row and Cloud Run / local dispatch.
    """
    from core.om_agent.executor import STALE_RUN_MINUTES, queue_run
    from dashboard.state import (
        _start_local_agent,
        _trigger_cloud_run_job,
        agent_dispatch_mode,
    )

    mode = agent_dispatch_mode()
    if mode in ("azure", "aws"):
        return {"error": f"On-demand agent runs are not yet wired for "
                f"cloud={mode}"}, 501

    trigger_key = f"manual:{actor}:{datetime.now().isoformat(timespec='seconds')}"
    with get_connection("om") as conn:
        if conn.execute("SELECT 1 FROM incident_tracker WHERE incident_id = ?",
                        (incident_id,)).fetchone() is None:
            return {"error": "incident not found"}, 404
        in_flight = conn.execute(
            "SELECT run_id, status, trigger_key FROM agent_runs "
            " WHERE incident_id = ? AND trigger = 'manual' AND ("
            "   (status = 'queued' AND started_at >= NOW() - make_interval(mins => ?)) "
            "   OR (status = 'running' AND started_at >= NOW() - make_interval(mins => ?)))"
            " ORDER BY run_id DESC LIMIT 1",
            (incident_id, QUEUE_TIMEOUT_MINUTES, STALE_RUN_MINUTES)).fetchone()
        if in_flight is not None:
            return {"error": "a run is already in flight for this ticket",
                    "run_id": in_flight["run_id"],
                    "trigger_key": in_flight["trigger_key"]}, 409
        run_id = queue_run(conn, incident_id=incident_id, trigger="manual",
                           trigger_key=trigger_key)
        conn.commit()

    # --force: office_manager.py refuses a second run of the same agent, and the
    # 15-minute poll IS the same agent. A manual run is safe alongside it — it
    # touches one ticket under its own unique key and never the mail cursor.
    argv = ["--incident", str(incident_id), "--trigger", "manual",
            "--trigger-key", trigger_key]
    try:
        if mode == "cloud":
            _trigger_cloud_run_job("om_case_agent", argv + ["--force"])
        else:
            script = ROOT / "modules" / "om-manager" / "scripts" / "8-case-agent.py"
            _start_local_agent("om_case_agent", script, argv)
    except Exception as exc:  # noqa: BLE001
        logger.exception("agent run dispatch failed for incident %s", incident_id)
        with get_connection("om") as conn:
            conn.execute(
                "UPDATE agent_runs SET status = 'failed', finished_at = NOW(), "
                "       error = ? WHERE run_id = ? AND status = 'queued'",
                (f"dispatch failed: {type(exc).__name__}: {exc}"[:1000], run_id))
            conn.commit()
        return {"error": f"Could not start the run: {exc}"}, 500

    return {"incident_id": incident_id, "trigger_key": trigger_key,
            "run_id": run_id, "mode": mode, "status": "queued"}, 202


@om_bp.route("/api/om/agent/run/status", methods=["GET"])
@require_role("admin", "field_ops", access=ACCESS_PORTFOLIO)
def api_om_agent_run_status():
    """One manual run, read by its unique key — never by comparing timestamps
    across the job's and the dashboard's clocks (the AP fetch lesson)."""
    incident_id = flask_request.args.get("incident_id", type=int)
    trigger_key = flask_request.args.get("trigger_key", "")
    if not incident_id or not trigger_key:
        return jsonify({"error": "incident_id and trigger_key are required"}), 400
    with get_connection("om") as conn:
        if not _incident_in_scope(conn, incident_id):
            return jsonify({"error": "no such run"}), 404
        run = conn.execute(
            "SELECT run_id, status, error, started_at, finished_at, prompt_tokens, "
            "       output_tokens, thought_tokens, model, attempts, "
            "       (status = 'queued' AND started_at < NOW() - make_interval(mins => ?)) "
            "         AS never_started "
            "  FROM agent_runs WHERE incident_id = ? AND trigger = 'manual' "
            "   AND trigger_key = ?",
            (QUEUE_TIMEOUT_MINUTES, incident_id, trigger_key)).fetchone()
        if run is None:
            return jsonify({"error": "no such run"}), 404
        run = dict(run)
        proposals = []
        if run["status"] not in ("queued", "running"):
            proposals = [dict(r) for r in conn.execute(
                "SELECT proposal_id, action, mode, status, blocked_reason, rationale "
                "  FROM agent_proposals WHERE run_id = ? ORDER BY proposal_id",
                (run["run_id"],)).fetchall()]
    state = run["status"]
    if run.pop("never_started"):
        state = "never_started"
    done = state not in ("queued", "running")
    for key in ("started_at", "finished_at"):
        if run.get(key) is not None:
            run[key] = str(run[key])
    return jsonify({"incident_id": incident_id, "trigger_key": trigger_key,
                    "state": state, "done": done, "run": run,
                    "proposals": proposals})


@om_bp.route("/api/om/incidents")
@require_role("admin", "field_ops", access=ACCESS_PORTFOLIO)
def api_om_incidents():
    """Return open (or all) incidents from om_db for the O&M Console."""
    status_filter = flask_request.args.get("status", "open")
    try:
        with get_connection("om") as conn:
            if status_filter == "open":
                rows = conn.execute("""
                    SELECT i.*, v.company_name AS vendor_name, v.dispatch_email
                    FROM incident_tracker i
                    LEFT JOIN vendor_contacts v ON i.vendor_id = v.vendor_id
                    WHERE i.status != 'CLOSED'
                    ORDER BY
                      CASE i.priority WHEN 'HIGH_PRIORITY' THEN 0 ELSE 1 END,
                      i.detected_at ASC
                """).fetchall()
            else:
                rows = conn.execute("""
                    SELECT i.*, v.company_name AS vendor_name, v.dispatch_email
                    FROM incident_tracker i
                    LEFT JOIN vendor_contacts v ON i.vendor_id = v.vendor_id
                    ORDER BY i.detected_at DESC
                    LIMIT 200
                """).fetchall()

        result = []
        now = datetime.now()
        for r in rows:
            d = dict(r)
            if d.get("detected_at"):
                try:
                    detected = _parse_dt(d["detected_at"])
                    d["days_open"] = (now - detected).days
                except Exception:
                    d["days_open"] = None
            else:
                d["days_open"] = None

            # Days vendor has been silent (DISPATCHED only, no reply yet)
            d["days_no_reply"] = None
            if d.get("status") == "DISPATCHED" and d.get("dispatch_email_sent_at") and not d.get("last_vendor_reply_at"):
                try:
                    sent = _parse_dt(d["dispatch_email_sent_at"])
                    d["days_no_reply"] = (now - sent).days
                except Exception:
                    pass

            result.append(d)

        if _request_scope_llcs() is not None:
            # A ticket with no site belongs to the home portfolio, not to
            # nobody: unassigned vendor reports are still somebody's work.
            result = [d for d in result if _site_visible(d.get("site_id"))]

        return jsonify(result)
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@om_bp.route("/api/om/dispatch", methods=["POST"])
@require_role("admin", "field_ops", access=ACCESS_PORTFOLIO)
def api_om_dispatch():
    """
    Perform a dispatch action on a single incident.
    Body: {"incident_id": N, "action": "dispatch"|"redispatch"|"close"}
    """
    data = flask_request.get_json(silent=True) or {}
    incident_id = data.get("incident_id")
    action = data.get("action")

    if not incident_id or not action:
        return jsonify({"error": "incident_id and action required"}), 400
    try:
        incident_id = int(incident_id)
    except (TypeError, ValueError):
        return jsonify({"error": "incident_id must be an integer"}), 400

    # Close, dispatch and redispatch all act on ONE ticket, and a dispatch can
    # send vendor mail: the caller must hold the role on its portfolio.
    if _caller_scope_llcs() is not None:
        with get_connection("om") as conn:
            denied = _ticket_denied(conn, incident_id)
        if denied:
            return denied

    if action == "close":
        try:
            with get_connection("om") as conn:
                conn.execute(
                    "UPDATE incident_tracker SET status='CLOSED', closed_at=CURRENT_TIMESTAMP, "
                    "updated_at=CURRENT_TIMESTAMP WHERE incident_id=?",
                    (incident_id,)
                )
                # A PM ticket closed here must complete its work order too, or
                # the work order stays 'scheduled' and prints OVERDUE forever
                # (2-triage.py does the same when a vendor confirms).
                conn.execute(
                    "UPDATE pm_work_orders SET status='complete', "
                    "completed_at=COALESCE(completed_at, CURRENT_DATE) "
                    "WHERE incident_id=? AND status != 'complete'",
                    (incident_id,)
                )
            # The closed ticket becomes precedent for the case agent. Best
            # effort and AFTER the close committed: indexing can never undo or
            # fail the close (index_closed_case swallows and logs its errors).
            from core.om_case.summary import index_closed_case
            index_closed_case(incident_id)
            return jsonify({"ok": True, "status": "CLOSED"})
        except Exception:
            logger.exception("API error at %s", flask_request.path)
            return jsonify({"error": "Internal server error"}), 500

    elif action in ("dispatch", "redispatch"):
        flag = "--dispatch-incident" if action == "dispatch" else "--redispatch-incident"
        script = ROOT / "modules" / "om-manager" / "scripts" / "3-dispatch.py"
        if not script.exists():
            return jsonify({"error": "dispatch script not found"}), 500

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        try:
            result = subprocess.run(
                [sys.executable, str(script), flag, str(incident_id)],
                cwd=str(script.parent.parent),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            ok = result.returncode == 0
            output = (result.stdout + "\n" + result.stderr).strip()[-3000:]
            return jsonify({"ok": ok, "output": output, "returncode": result.returncode})
        except subprocess.TimeoutExpired:
            return jsonify({"error": "Timed out after 120s"}), 504
        except Exception:
            logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

    else:
        return jsonify({"error": f"Unknown action: {action}"}), 400

# The group an inverter falls in when its site has no region: unknown is shown
# as unknown, never filed under a real state.
_NO_REGION = "UNASSIGNED"


@om_bp.route("/api/inverters")
@require_role("admin", "field_ops", "analyst", access=ACCESS_PORTFOLIO)
def api_inverters():
    """Return inverter status matrix grouped by each site's region (the
    state or territory code in site_registry.region).

    Status is determined by CF-first logic (v2):
      1. CF data is primary: last_cf_status from daily brief persists
      2. Ticket status is secondary overlay
      Algorithm per inverter:
        - last_cf_status = 'non-working'  → critical
        - last_cf_status = 'underperforming' → warning
        - last_cf_status = 'normal' + no open tickets → normal
        - last_cf_status = 'normal' + open tickets → warning (recovery advisory)
        - last_cf_status IS NULL (no CF data yet) → fall back to ticket-based:
            no tickets = normal, HIGH_PRIORITY = critical, else warning
    """
    try:
        with get_connection("om") as conn:
            # Check if CF columns exist (graceful migration)
            cf_cols_exist = False
            try:
                check = conn.execute(
                    "SELECT last_cf_status FROM inverter_registry LIMIT 0"
                )
                cf_cols_exist = True
            except Exception:
                pass

            if cf_cols_exist:
                rows = conn.execute("""
                    SELECT
                        ir.ae_inverter_name,
                        ir.ae_site_name,
                        s.region                              AS region,
                        COALESCE(s.project_co, ir.ae_site_name) AS project_co,
                        ir.last_cf_status,
                        ir.last_cf_pct,
                        ir.last_cf_date,
                        ir.site_avg_cf_pct,
                        COUNT(i.incident_id)
                            AS open_incidents,
                        SUM(CASE WHEN i.priority = 'HIGH_PRIORITY' THEN 1 ELSE 0 END)
                            AS critical_count,
                        MAX(i.status) AS worst_ticket_status
                    FROM inverter_registry ir
                    LEFT JOIN site_registry s ON s.site_id = ir.site_id
                    LEFT JOIN incident_tracker i
                        ON  i.ae_inverter_name = ir.ae_inverter_name
                        AND i.status NOT IN ('CLOSED')
                    GROUP BY ir.ae_inverter_name, ir.ae_site_name, s.region, s.project_co,
                             ir.last_cf_status, ir.last_cf_pct, ir.last_cf_date,
                             ir.site_avg_cf_pct
                    ORDER BY s.region, ir.ae_site_name, ir.ae_inverter_name
                """).fetchall()
            else:
                # Fallback: old query without CF columns
                rows = conn.execute("""
                    SELECT
                        ir.ae_inverter_name,
                        ir.ae_site_name,
                        s.region                              AS region,
                        COALESCE(s.project_co, ir.ae_site_name) AS project_co,
                        CAST(NULL AS TEXT) AS last_cf_status,
                        CAST(NULL AS FLOAT) AS last_cf_pct,
                        CAST(NULL AS TEXT) AS last_cf_date,
                        CAST(NULL AS FLOAT) AS site_avg_cf_pct,
                        COUNT(i.incident_id)
                            AS open_incidents,
                        SUM(CASE WHEN i.priority = 'HIGH_PRIORITY' THEN 1 ELSE 0 END)
                            AS critical_count,
                        MAX(i.status) AS worst_ticket_status
                    FROM inverter_registry ir
                    LEFT JOIN site_registry s ON s.site_id = ir.site_id
                    LEFT JOIN incident_tracker i
                        ON  i.ae_inverter_name = ir.ae_inverter_name
                        AND i.status != 'CLOSED'
                    GROUP BY ir.ae_inverter_name, ir.ae_site_name, s.region, s.project_co
                    ORDER BY s.region, ir.ae_site_name, ir.ae_inverter_name
                """).fetchall()

        llcs = _request_scope_llcs()
        if llcs is not None:
            rows = [r for r in rows if r["project_co"] in llcs]

        # Grouped by whatever regions the rows carry. Three state codes used to
        # be listed here, and a site anywhere else was shown under the first.
        result: dict = {}
        totals = {"normal": 0, "warning": 0, "critical": 0, "unknown": 0}

        for r in rows:
            d = dict(r)
            state    = (d.get("region") or "").strip().upper() or _NO_REGION
            open_ct  = int(d["open_incidents"] or 0)
            crit_ct  = int(d["critical_count"] or 0)
            cf_status = (d.get("last_cf_status") or "").lower()
            cf_pct    = d.get("last_cf_pct")
            cf_date   = d.get("last_cf_date")
            site_avg  = d.get("site_avg_cf_pct")
            ticket_st = d.get("worst_ticket_status")

            # ── CF-first status determination ──
            if cf_status == "unknown":
                # An unreadable reading is no-data, not a fault and not a pass.
                # Render grey (never red, never green) so absence is visible.
                status = "unknown"
                note = "CF unknown (no data)"
                if open_ct:
                    note += f" + {open_ct} ticket(s)"
            elif cf_status == "non-working":
                status = "critical"
                note = f"CF={cf_pct:.1f}% (Non-Working)" if cf_pct is not None else "Non-Working (CF~0)"
                if open_ct:
                    note += f" + {open_ct} ticket(s)"
            elif cf_status == "underperforming":
                status = "warning"
                note = f"CF={cf_pct:.1f}% (Underperforming"
                if site_avg is not None:
                    note += f", site avg={site_avg:.1f}%"
                note += ")"
                if open_ct:
                    note += f" + {open_ct} ticket(s)"
            elif cf_status == "normal":
                if open_ct == 0:
                    status = "normal"
                    note = None
                else:
                    # CF says normal but ticket is still open → recovery advisory
                    status = "warning"
                    note = f"CF={cf_pct:.1f}% (Normal — recovery?) + {open_ct} open ticket(s)"
            else:
                # No CF data — fall back to ticket-based logic
                if open_ct == 0:
                    status = "normal"
                    note = None
                elif crit_ct > 0:
                    status = "critical"
                    note = f"{open_ct} open ticket(s), {crit_ct} HIGH_PRIORITY"
                else:
                    status = "warning"
                    note = f"{open_ct} open ticket(s)"

            totals[status] += 1
            inv_entry = {
                "id":     d["ae_inverter_name"] or "—",
                "site":   d["ae_site_name"] or "—",
                "status": status,
                "incident_note": note,
            }
            # Include CF details for frontend tooltips
            if cf_cols_exist and cf_status:
                inv_entry["cf_pct"] = round(cf_pct, 1) if cf_pct is not None else None
                inv_entry["cf_date"] = cf_date
                inv_entry["cf_status"] = cf_status
                inv_entry["site_avg_cf_pct"] = round(site_avg, 1) if site_avg is not None else None
            result.setdefault(state, []).append(inv_entry)

        # ── Add geo cluster data to each inverter ──
        try:
            eps_km = float(flask_request.args.get("eps_km", 64))
            min_samples = int(flask_request.args.get("min_samples", 2))
            cluster_map = {}
            try:
                # get_site_cluster_map calls get_cluster_summary internally so
                # isolated sites (DBSCAN noise, raw id=-1) receive unique
                # synthetic IDs that match what /api/geo-clusters returns.
                from core.geo_clustering import get_site_cluster_map
                cluster_map = get_site_cluster_map(eps_km=eps_km, min_samples=min_samples)
            except Exception:
                logger.debug("Geo clustering failed for /api/inverters extension", exc_info=True)

            for state_name in result:
                for inv in result[state_name]:
                    site_name = inv.get("site", "")
                    match = cluster_map.get(site_name)
                    if match:
                        inv["cluster_id"] = match["cluster_id"]
                        inv["cluster_label"] = match["cluster_label"]
                    else:
                        inv["cluster_id"] = None
                        inv["cluster_label"] = None
        except Exception:
            pass

        return jsonify({
            "inverters": result,
            "totals": {"total": sum(totals.values()), **totals},
        })
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@om_bp.route("/api/geo-clusters")
@require_role("admin", "field_ops", "analyst")
def api_geo_clusters():
    """Return geo-clustered site data with inverter status per cluster.

    Query params:
        eps_km      — clustering radius in km (default 64, ~40 miles)
        min_samples — minimum sites to form a cluster (default 2)
    """
    try:
        eps_km = float(flask_request.args.get("eps_km", 64))
        min_samples = int(flask_request.args.get("min_samples", 2))

        sites = load_sites()
        if _request_scope_llcs() is not None:
            entity_llc = {e.get("id"): e.get("legal_name")
                          for e in get_config("entities").get("entities", [])}
            sites = [s for s in sites
                     if _llc_in_scope(entity_llc.get(s.get("entity_id")))]
        cluster_results = compute_geo_clusters(sites, eps_km=eps_km, min_samples=min_samples)
        summary = get_cluster_summary(cluster_results)

        # ── Enrich clusters with inverter status counts ──
        try:
            conn = get_connection("om")
            inv_rows = conn.execute("""
                SELECT
                    ir.ae_site_name,
                    COUNT(i.incident_id) AS open_incidents,
                    SUM(CASE WHEN i.priority = 'HIGH_PRIORITY' THEN 1 ELSE 0 END) AS critical_count
                FROM inverter_registry ir
                LEFT JOIN incident_tracker i
                    ON  i.ae_inverter_name = ir.ae_inverter_name
                    AND i.status != 'CLOSED'
                GROUP BY ir.ae_site_name
            """).fetchall()
            conn.close()

            site_status = {}
            for r in inv_rows:
                d = dict(r)
                open_ct = int(d["open_incidents"] or 0)
                crit_ct = int(d["critical_count"] or 0)
                if open_ct == 0:
                    site_status[d["ae_site_name"]] = "normal"
                elif crit_ct > 0:
                    site_status[d["ae_site_name"]] = "critical"
                else:
                    site_status[d["ae_site_name"]] = "warning"
        except Exception:
            site_status = {}

        # Build name → cluster lookup
        name_to_cluster = {}
        for cr in cluster_results:
            name_to_cluster[cr.get("display_name", "")] = cr["cluster_id"]
            name_to_cluster[cr.get("monitoring_system_name", "")] = cr["cluster_id"]

        for cluster in summary:
            status_counts = {"normal": 0, "warning": 0, "critical": 0, "unknown": 0}
            for site in cluster["sites"]:
                sname = site.get("display_name", "")
                mname = site.get("monitoring_system_name", "")
                st = site_status.get(sname) or site_status.get(mname) or "unknown"
                if st in status_counts:
                    status_counts[st] += 1
                else:
                    status_counts["unknown"] += 1
            cluster["status_summary"] = status_counts

        return jsonify({
            "clusters": summary,
            "params": {"eps_km": eps_km, "min_samples": min_samples},
        })
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@om_bp.route("/api/storage/registry")
@require_role("admin", "finance", "field_ops", access=ACCESS_PORTFOLIO)
def api_storage_registry():
    """List all BESS assets from storage_registry."""
    try:
        with get_connection("om") as conn:
            # The page reads capacity_kwh / power_kw / manufacturer / soh_pct /
            # cycle_count; the table has nameplate_kwh / nameplate_kw / oem and
            # keeps state of health in the daily summary. Returning the raw row
            # rendered a 13.5 kWh battery as "0 kWh, 0 kW, SOH 0.0%"
            # (2026-11-13). Unknown stays None — the page prints a dash.
            rows = conn.execute(
                "SELECT sr.*, sr.nameplate_kwh AS capacity_kwh, sr.nameplate_kw AS power_kw, "
                "       sr.oem AS manufacturer, d.soh_pct, d.report_date AS last_report_date, "
                "       c.cycle_count "
                "FROM storage_registry sr "
                "LEFT JOIN LATERAL (SELECT soh_pct, report_date FROM bess_daily_summary "
                "   WHERE storage_id = sr.storage_id ORDER BY report_date DESC LIMIT 1) d ON TRUE "
                "LEFT JOIN LATERAL (SELECT SUM(cycles) AS cycle_count FROM bess_daily_summary "
                "   WHERE storage_id = sr.storage_id) c ON TRUE "
                "ORDER BY sr.project_co"
            ).fetchall()
            out = []
            for r in _pf_filter([dict(r) for r in rows]):
                for k in ("install_date", "warranty_end", "last_report_date"):
                    if r.get(k) is not None:
                        r[k] = str(r[k])[:10]
                out.append(r)
            return jsonify(out)
    except Exception:
        logger.exception("storage registry list failed")
        return jsonify([])

@om_bp.route("/api/storage/daily")
@require_role("admin", "finance", "analyst", access=ACCESS_PORTFOLIO)
def api_storage_daily():
    """BESS daily summary — last 30 days per asset."""
    try:
        days = min(int(flask_request.args.get("days", 30)), 365)
        with get_connection("om") as conn:
            q = ("SELECT * FROM bess_daily_summary "
                 "WHERE report_date >= CURRENT_DATE - make_interval(days => ?)")
            params = [days]
            llcs = _request_scope_llcs()
            if llcs is not None:
                q += (" AND storage_id IN (SELECT storage_id FROM storage_registry "
                      "WHERE project_co = ANY(?))")
                params.append(list(llcs))
            q += " ORDER BY report_date DESC"
            rows = conn.execute(q, params).fetchall()
            return jsonify([dict(r) for r in rows])
    except Exception:
        logger.exception("storage daily list failed")
        return jsonify([])

@om_bp.route("/api/storage/size", methods=["POST"])
@require_role("admin", "finance")
def api_storage_size():
    """B3 — run the BESS sizing calculator for a given load/PV/tariff profile."""
    try:
        from core.bess_calculator import size_bess
        data = flask_request.get_json(force=True) or {}
        result = size_bess(
            peak_load_kw=float(data.get("peak_load_kw", 0) or 0),
            annual_consumption_kwh=float(data.get("annual_consumption_kwh", 0) or 0),
            params=data.get("params") or {},
            pv_profile_kwh=data.get("pv_profile_kwh"),
            tariff=data.get("tariff"),
        )
        return jsonify(result)
    except Exception as e:
        logger.exception("storage sizing failed")
        return jsonify({"error": str(e)}), 500

@om_bp.route("/api/storage/site-defaults", methods=["GET"])
@require_role("admin", "finance")
def api_storage_site_defaults():
    """Sizing-calculator prefill: SPV project companies with sizing defaults.

    Peak load defaults to the PV system size; annual energy is the last
    year's measured generation from performance_kpi_daily (extrapolated to
    365 days when coverage is partial), falling back to the design estimate
    system_kw_dc x sun_hours_default x 365 when no measurement exists. A
    site with neither reports nulls — the GUI leaves those fields for the
    human rather than prefill an invented number.
    """
    return jsonify({"sites": storage_sizing_defaults()})


def storage_sizing_defaults() -> list:
    """SPV project companies with their sizing defaults, RBAC-scoped.

    Module-level rather than inline in the route because TWO surfaces need
    exactly this list: the Storage → Sizing Calculator page (via the route)
    and the ``Run — BESS Sizing Calculator`` modal's project-company dropdown
    (via ``state.OPTION_SOURCES``). A second copy of the query is how those
    two surfaces would drift apart again — which is the defect this whole
    change exists to remove.
    """
    try:
        with get_connection("om") as conn:
            q = (
                "SELECT sr.project_co, sr.system_kw_dc, sr.sun_hours_default, "
                "       SUM(k.actual_kwh) AS measured_kwh, "
                "       COUNT(k.actual_kwh) AS measured_days "
                "FROM site_registry sr "
                "LEFT JOIN performance_kpi_daily k "
                "       ON k.site_id = sr.site_id "
                "      AND k.report_date >= CURRENT_DATE - 365 "
                "WHERE sr.entity_type = 'spv'"
            )
            params: list = []
            llcs = _request_scope_llcs()
            if llcs is not None:
                q += " AND sr.project_co = ANY(?)"
                params.append(list(llcs))
            q += (" GROUP BY sr.project_co, sr.system_kw_dc, "
                  "sr.sun_hours_default ORDER BY sr.project_co")
            rows = conn.execute(q, params).fetchall()
        return [_sizing_defaults(dict(r)) for r in rows]
    except Exception:
        logger.exception("storage site-defaults failed")
        return []


def _sizing_defaults(row: dict) -> dict:
    """One project company's sizing prefill, from whatever data it has.

    Preference order: a year of measured generation; a partial measurement
    (>= 30 days) extrapolated to 365; the design estimate kw x sun_hours x 365;
    nothing — annual_kwh None, so the GUI leaves the field to the human
    instead of prefilling an invented number.
    """
    kw = row.get("system_kw_dc")
    measured = row.get("measured_kwh")
    days = row.get("measured_days") or 0
    if measured and days >= 30:
        annual = round(measured * (365.0 / days))
        source = "measured" if days >= 300 else "extrapolated"
    elif kw and row.get("sun_hours_default"):
        annual = round(kw * row["sun_hours_default"] * 365)
        source = "estimated"
    else:
        annual, source = None, None
    return {
        "project_co": row.get("project_co"),
        "system_kw_dc": kw,
        "annual_kwh": annual,
        "annual_kwh_source": source,
    }


@om_bp.route("/api/storage/scenarios", methods=["GET"])
@require_role("admin", "finance")
def api_storage_scenarios():
    """B3 — list saved BESS sizing scenarios."""
    try:
        with get_connection("office_manager") as conn:
            rows = conn.execute(
                "SELECT * FROM bess_scenarios ORDER BY created_at DESC LIMIT 200"
            ).fetchall()
            return jsonify(_pf_filter([dict(r) for r in rows]))
    except Exception:
        logger.exception("storage scenarios list failed")
        return jsonify([])

@om_bp.route("/api/storage/scenarios", methods=["POST"])
@require_role("admin", "finance")
def api_storage_scenarios_post():
    """B3 — save a BESS sizing scenario."""
    try:
        data = flask_request.get_json(force=True) or {}
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"error": "name required"}), 400
        if not _llc_in_scope(data.get("project_co")):
            return jsonify({"error": "unknown project company"}), 404
        with get_connection("office_manager") as conn:
            conn.execute(
                "INSERT INTO bess_scenarios (project_co, name, inputs, outputs, created_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (data.get("project_co"), name,
                 json.dumps(data.get("inputs") or {}),
                 json.dumps(data.get("outputs") or {}),
                 _iap_actor()),
            )
        return jsonify({"status": "saved"}), 201
    except Exception as e:
        logger.exception("storage scenario save failed")
        return jsonify({"error": str(e)}), 500

@om_bp.route("/api/om/vendors", methods=["GET"])
@require_role("field_ops", "admin", "analyst")
def api_om_vendors():
    """List vendor contacts for O&M "+ Add" form dropdowns."""
    conn = get_connection("om")
    try:
        rows = conn.execute(
            "SELECT vendor_id, company_name FROM vendor_contacts ORDER BY company_name"
        ).fetchall()
        return jsonify({"vendors": [
            {"vendor_id": r["vendor_id"], "company_name": r["company_name"]}
            for r in rows
        ]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/sla", methods=["GET"])
@require_role("field_ops", "admin", "analyst")
def api_om_sla():
    conn = get_connection("om")
    try:
        rows = conn.execute("SELECT * FROM sla_targets ORDER BY priority, vendor_id").fetchall()
        return jsonify({"sla_policies": [
            {
                "priority": r["priority"],
                "response_time_hours": r["response_hours"],
                "resolution_time_hours": r["resolution_hours"],
                "escalation_contact": None,
            }
            for r in rows
        ]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/sla", methods=["POST"])
@require_role("field_ops", "admin")
def api_om_sla_post():
    data = request.get_json(force=True)
    conn = get_connection("om")
    try:
        conn.execute(
            """INSERT INTO sla_targets (vendor_id, contract_ref, priority, response_hours, arrival_hours, resolution_hours)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (data.get("vendor_id"), data.get("contract_ref"), data.get("priority", "normal"),
             data.get("response_hours"), data.get("arrival_hours"), data.get("resolution_hours"))
        )
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/technicians", methods=["GET"])
@require_role("field_ops", "admin")
def api_om_technicians():
    conn = get_connection("om")
    try:
        rows = conn.execute("""
            SELECT t.technician_id, t.name, t.email, t.phone, t.skills,
                   t.active, vc.company_name, vc.specialty
            FROM technicians t
            LEFT JOIN vendor_contacts vc ON t.vendor_id = vc.vendor_id
            WHERE t.active = TRUE
            ORDER BY t.name
        """).fetchall()
        result = []
        for r in rows:
            skills = r["skills"] or []
            result.append({
                "name": r["name"],
                "company": r["company_name"],
                "specialty": r["specialty"] or (skills[0] if skills else None),
                "phone": r["phone"],
                "is_active": bool(r["active"]),
            })
        return jsonify({"technicians": result})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/technicians", methods=["POST"])
@require_role("field_ops", "admin")
def api_om_technicians_post():
    data = request.get_json(force=True)
    conn = get_connection("om")
    try:
        conn.execute(
            """INSERT INTO technicians (vendor_id, name, email, phone, skills, certifications, home_lat, home_lon)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (data.get("vendor_id"), data.get("name"), data.get("email"), data.get("phone"),
             json.dumps(data.get("skills", [])), json.dumps(data.get("certifications", [])),
             data.get("home_lat"), data.get("home_lon"))
        )
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/parts", methods=["GET"])
@require_role("field_ops", "admin", "analyst")
def api_om_parts():
    conn = get_connection("om")
    try:
        rows = conn.execute("SELECT * FROM parts_inventory ORDER BY category, name").fetchall()
        return jsonify({"parts": [
            {
                "part_name": r["name"],
                "sku": r["sku"],
                "category": r["category"],
                "quantity_on_hand": r["qty_on_hand"],
                "minimum_stock": r["reorder_point"],
            }
            for r in rows
        ]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/parts", methods=["POST"])
@require_role("field_ops", "admin")
def api_om_parts_post():
    data = request.get_json(force=True)
    conn = get_connection("om")
    try:
        conn.execute(
            """INSERT INTO parts_inventory (sku, name, category, qty_on_hand, reorder_point, location, unit_cost)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (data.get("sku"), data.get("name"), data.get("category"),
             int(data.get("qty_on_hand", 0)), int(data.get("reorder_point", 0)),
             data.get("location"), float(data.get("unit_cost", 0)))
        )
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/warranties", methods=["GET"])
@require_role("field_ops", "admin", "analyst")
def api_om_warranties():
    conn = get_connection("om")
    try:
        rows = conn.execute("SELECT * FROM equipment_warranty ORDER BY warranty_end DESC").fetchall()
        return jsonify({"warranties": [
            {
                "site_name": None,
                "equipment_type": r["asset_kind"],
                "vendor_name": r["oem"],
                "end_date": r["warranty_end"],
                "status": None,
            }
            for r in rows
        ]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/warranties", methods=["POST"])
@require_role("field_ops", "admin")
def api_om_warranties_post():
    data = request.get_json(force=True)
    conn = get_connection("om")
    try:
        conn.execute(
            """INSERT INTO equipment_warranty (asset_kind, asset_ref, serial_number, oem, warranty_start, warranty_end, terms_ref)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (data.get("asset_kind"), data.get("asset_ref"), data.get("serial_number"),
             data.get("oem"), data.get("warranty_start"), data.get("warranty_end"), data.get("terms_ref"))
        )
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/pm", methods=["GET"])
@require_role("field_ops", "admin", "analyst", access=ACCESS_PORTFOLIO)
def api_om_pm():
    """pm_schedule carries project_co directly, so a portfolio-scoped field_ops
    user must not see another portfolio's work orders — filter before shaping."""
    conn = get_connection("om")
    try:
        rows = conn.execute("SELECT * FROM pm_schedule WHERE completed = FALSE ORDER BY next_due").fetchall()
        from datetime import date as _date
        today = _date.today()
        out = []
        for r in _pf_filter([dict(r) for r in rows]):
            due = r["next_due"]
            # A past-due item is OVERDUE, not "Scheduled": a wasp treatment due
            # 08-04 sat under the same label as work due next January.
            days_overdue = (today - due).days if due and due < today else 0
            out.append({
                "work_order_id": r["pm_id"],
                "site_name": r["project_co"],
                "pm_type": r["task_name"],
                "assigned_technician": r["assigned_to"],
                "scheduled_date": str(due) if due else None,
                "status": ("Completed" if r["completed"]
                           else "Overdue" if days_overdue else "Scheduled"),
                "days_overdue": days_overdue,
            })
        return jsonify({"work_orders": out})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/work-orders", methods=["GET"])
@require_role("field_ops", "admin", "analyst")
def api_om_work_orders():
    """C4 — PM work orders (scheduled, dispatched, or all)."""
    status_filter = flask_request.args.get("status", "open")
    try:
        with get_connection("om") as conn:
            q = """SELECT wo.*, t.name AS task_name, t.checklist, t.cadence_months,
                          s.project_co, s.short_name
                   FROM pm_work_orders wo
                   JOIN pm_templates t ON wo.pm_id = t.pm_id
                   JOIN site_registry s ON wo.site_id = s.site_id"""
            params = []
            if status_filter == "open":
                q += " WHERE wo.status != 'complete'"
            elif status_filter != "all":
                q += " WHERE wo.status = %s"
                params.append(status_filter)
            q += " ORDER BY wo.due_date"
            rows = conn.execute(q, params).fetchall()
            return jsonify(_pf_filter([dict(r) for r in rows]))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@om_bp.route("/api/om/pm/<int:pm_id>/complete", methods=["POST"])
@require_role("field_ops", "admin")
def api_om_pm_complete(pm_id):
    conn = get_connection("om")
    try:
        from datetime import date
        owner = conn.execute("SELECT project_co FROM pm_schedule WHERE pm_id = %s",
                             (pm_id,)).fetchone()
        if owner is None or not _llc_in_scope(owner["project_co"]):
            return jsonify({"error": "not found"}), 404
        conn.execute(
            "UPDATE pm_schedule SET completed = TRUE, completed_date = %s, updated_at = NOW() WHERE pm_id = %s",
            (date.today().isoformat(), pm_id)
        )
        # Without this commit, close() -> pool.putconn() rolls the write back:
        # the UI reported the PM complete and pm_schedule never changed.
        conn.commit()
        return jsonify({"status": "completed"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/storage/dispatch/<int:storage_id>", methods=["GET"])
@require_role("field_ops", "admin", "analyst")
def api_storage_dispatch(storage_id):
    if not _storage_visible(storage_id):
        return jsonify([])
    conn = get_connection("om")
    try:
        rows = conn.execute(
            "SELECT * FROM dispatch_recommendation WHERE storage_id = %s ORDER BY interval_start DESC LIMIT 48",
            (storage_id,)
        ).fetchall()
        return jsonify([dict(r) for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/tariffs", methods=["GET"])
@require_role("analyst", "admin", "finance", access=ACCESS_PORTFOLIO)
def api_om_tariffs():
    """tariff_schedule carries project_co directly, so a portfolio-scoped user
    must not see another portfolio's utility rates — filter before shaping."""
    conn = get_connection("om")
    try:
        rows = conn.execute("SELECT * FROM tariff_schedule ORDER BY project_co, effective_date DESC").fetchall()
        return jsonify({"tariffs": [
            {
                "utility_name": r["utility"],
                "rate_schedule": None,
                "season": r["season"],
                "period": None,
                "energy_rate_usd_kwh": r["export_rate_per_kwh"],
                "demand_rate_usd_kw": r["demand_charge_per_kw"],
            }
            for r in _pf_filter([dict(r) for r in rows])
        ]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/om/tariffs", methods=["POST"])
@require_role("field_ops", "admin", "analyst")
def api_om_tariffs_post():
    data = request.get_json(force=True)
    # a write naming an entity is a write to that entity's portfolio
    if not _llc_in_scope(data.get("project_co")):
        return jsonify({"error": "unknown project company"}), 404
    conn = get_connection("om")
    try:
        conn.execute(
            """INSERT INTO tariff_schedule (project_co, utility, effective_date, season, tou_periods, demand_charge_per_kw, export_rate_per_kwh)
               VALUES (%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (project_co, effective_date, season) DO NOTHING""",
            (data.get("project_co"), data.get("utility"), data.get("effective_date"), data.get("season"),
             json.dumps(data.get("tou_periods", [])),
             float(data.get("demand_charge_per_kw", 0) or 0), float(data.get("export_rate_per_kwh", 0) or 0))
        )
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/monitoring/pr", methods=["GET"])
@require_role("analyst", "admin", access=ACCESS_PORTFOLIO)
def api_monitoring_pr():
    """Daily performance ratio per project company, newest first.

    Read from ``performance_kpi_daily`` — the daily KPI feed
    (scripts/populate_performance_kpi.py). A day with no telemetry has NULL
    actual_kwh and therefore no PR: it is returned as unknown, not as 0%.
    Project company LLCs only — an entity with no expected-energy baseline
    can never have a PR.
    ``?days=N`` (default 30, max 365).
    """
    try:
        days = max(1, min(int(flask_request.args.get("days", 30)), 365))
    except ValueError:
        days = 30
    conn = get_connection("om")
    try:
        rows = conn.execute(
            """
            SELECT k.report_date AS record_date,
                   COALESCE(NULLIF(s.short_name, ''), s.project_co) AS site_name,
                   s.project_co, k.performance_ratio, k.availability_pct,
                   k.actual_kwh, k.expected_kwh
              FROM performance_kpi_daily k
              JOIN site_registry s ON s.site_id = k.site_id
             WHERE k.report_date >= CURRENT_DATE - make_interval(days => %s)
               AND s.entity_type = 'spv'
             ORDER BY k.report_date DESC, site_name
             LIMIT 4000
            """, (days,)).fetchall()
        records = []
        for r in _pf_filter([dict(x) for x in rows]):
            pr = r.get("performance_ratio")
            records.append({
                "record_date": str(r["record_date"])[:10] if r.get("record_date") else None,
                "site_name": r.get("site_name"),
                "pr_percent": round(pr * 100, 1) if pr is not None else None,
                "availability_percent": r.get("availability_pct"),
                "actual_kwh": r.get("actual_kwh"),
                "expected_kwh": r.get("expected_kwh"),
            })
        return jsonify({"records": records, "window_days": days})
    except Exception as e:
        logger.exception("monitoring PR query failed")
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@om_bp.route("/api/monitoring/correlations", methods=["GET"])
@require_role("analyst", "admin", access=ACCESS_PORTFOLIO)
def api_monitoring_correlations():
    """Wrapped contract for loadPerfCorr (dashboard.html expects d.correlations).

    Frontend reads: factor_1, factor_2, correlation. The old default branch
    queried a `fault_correlations` table that has no DDL anywhere in the repo
    (phantom — the endpoint 500'd), so the default branch now computes Pearson
    correlations from om.performance_kpi_daily over the last 90 days
    (actual vs expected production; PR vs availability). source=alert keeps the
    legacy bare-array alert_correlation_log shape unchanged.
    """
    source = request.args.get("source", "fault")
    conn = get_connection("om")
    try:
        if source == "alert":
            days = request.args.get("days", 30, type=int)
            rows = conn.execute(
                """
                SELECT ae_site_name, report_date, inverter_count_affected,
                       site_inverter_count, uniform_drop_pct, classification,
                       confidence, suppressed, basis
                FROM alert_correlation_log
                WHERE report_date >= CURRENT_DATE - (%s || ' days')::interval
                ORDER BY report_date DESC
                LIMIT 500
                """,
                (days,),
            ).fetchall()
            result = []
            for r in rows:
                result.append({
                    "ae_site_name": r["ae_site_name"],
                    "report_date": str(r["report_date"]),
                    "inverter_count_affected": int(r["inverter_count_affected"] or 0),
                    "site_inverter_count": int(r["site_inverter_count"] or 0),
                    "uniform_drop_pct": float(r["uniform_drop_pct"] or 0),
                    "classification": r["classification"],
                    "confidence": float(r["confidence"] or 0),
                    "suppressed": bool(r["suppressed"]),
                    "basis": r["basis"],
                })
            return jsonify(result)

        q = ("""
            SELECT k.actual_kwh, k.expected_kwh, k.performance_ratio, k.availability_pct
            FROM performance_kpi_daily k
            JOIN site_registry s ON s.site_id = k.site_id
            WHERE k.report_date >= CURRENT_DATE - make_interval(days => 90)
            """)
        params = []
        llcs = _request_scope_llcs()
        if llcs is not None:
            q += " AND s.project_co = ANY(?)"
            params.append(list(llcs))
        rows = conn.execute(q, params).fetchall()
        data = [dict(r) for r in rows]

        def _pearson(xs, ys):
            n = len(xs)
            if n < 2:
                return None
            mx = sum(xs) / n
            my = sum(ys) / n
            num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
            den = (sum((x - mx) ** 2 for x in xs)
                   * sum((y - my) ** 2 for y in ys)) ** 0.5
            if den == 0:
                return None
            return round(num / den, 3)

        paired_ae = [(r["actual_kwh"], r["expected_kwh"]) for r in data
                     if r.get("actual_kwh") is not None
                     and r.get("expected_kwh") is not None]
        paired_pa = [(r["performance_ratio"], r["availability_pct"]) for r in data
                     if r.get("performance_ratio") is not None
                     and r.get("availability_pct") is not None]

        correlations = []
        if paired_ae:
            corr = _pearson(*zip(*paired_ae))
            if corr is not None:
                correlations.append({
                    "factor_1": "actual_kwh",
                    "factor_2": "expected_kwh",
                    "correlation": corr,
                })
        if paired_pa:
            corr = _pearson(*zip(*paired_pa))
            if corr is not None:
                correlations.append({
                    "factor_1": "performance_ratio",
                    "factor_2": "availability_pct",
                    "correlation": corr,
                })
        return jsonify({"correlations": correlations})
    except Exception as e:
        logger.exception("monitoring correlations query failed")
        return jsonify({"error": str(e)}), 500
    finally:
        try:
            conn.close()
        except Exception:
            pass

@om_bp.route("/api/om/alert-quality", methods=["GET"])
@require_role("field_ops", "analyst", "admin")
def api_om_alert_quality():
    """A3 — alert-correlation suppression log (audit: what was suppressed and why).

    Frontend expects a `metrics` object. The log has no response-time column
    (verified in db/schema_postgres.sql), so avg_response_hours is always None
    and renders as '—' in the UI. true_positive_rate is the share of alerts
    classified 'genuine_fault' (the only classification that represents a real
    fault in the log's vocabulary: weather_transient | curtailment | genuine_fault).
    """
    try:
        with get_connection("om") as conn:
            rows = conn.execute(
                "SELECT * FROM alert_correlation_log "
                "ORDER BY report_date DESC, id DESC LIMIT 200"
            ).fetchall()
        if _request_scope_llcs() is not None:
            rows = [r for r in rows if _ae_site_visible(r["ae_site_name"])]
        total = len(rows)
        genuine = sum(1 for r in rows if (r["classification"] or "").lower() == "genuine_fault")
        return jsonify({"metrics": {
            "total_alerts": total,
            "true_positive_rate": round(genuine / total * 100, 1) if total else 0,
            "avg_response_hours": None,
        }})
    except Exception:
        logger.exception("alert quality log failed")
        return jsonify({"metrics": {
            "total_alerts": 0,
            "true_positive_rate": 0,
            "avg_response_hours": None,
        }})

@om_bp.route("/api/om/warranty", methods=["GET"])
@require_role("field_ops", "finance", "admin")
def api_om_warranty():
    """C3 — equipment warranties, optionally only those expiring within ?expiring=N days."""
    try:
        with get_connection("om") as conn:
            q = "SELECT * FROM equipment_warranty"
            params = []
            expiring = flask_request.args.get("expiring")
            if expiring:
                q += " WHERE warranty_end <= CURRENT_DATE + make_interval(days => ?)"
                params.append(int(expiring))
            q += " ORDER BY warranty_end"
            rows = conn.execute(q, params).fetchall()
            return jsonify([dict(r) for r in rows])
    except Exception:
        logger.exception("warranty list failed")
        return jsonify([])

@om_bp.route("/api/om/sla-clocks", methods=["GET"])
@require_role("field_ops", "admin", "analyst")
def api_om_sla_clocks():
    """C1 — SLA countdown clocks for open incidents."""
    try:
        from core.monitoring.sla_engine import compute_sla_clocks
        clocks = compute_sla_clocks()
        if _caller_scope_llcs() is not None:
            with get_connection("om") as conn:
                clocks = [c for c in clocks
                          if _incident_in_scope(conn, c["incident_id"])]
        return jsonify(clocks)
    except Exception:
        logger.exception("SLA clocks failed")
        return jsonify([])

@om_bp.route("/api/om/dispatch/<int:site_id>", methods=["GET"])
@require_role("field_ops", "admin")
def api_om_dispatch_optimize(site_id: int):
    """C2 — Dispatch optimization: best technician for a site."""
    try:
        from core.monitoring.sla_engine import find_best_technician
        if not _site_visible(site_id):
            return jsonify([])
        skills = flask_request.args.get("skills", "")
        skill_list = [s.strip() for s in skills.split(",") if s.strip()] if skills else None
        priority = flask_request.args.get("priority", "")
        techs = find_best_technician(site_id, required_skills=skill_list, priority=priority)
        return jsonify(techs)
    except Exception:
        logger.exception("dispatch optimization failed")
        return jsonify([])

@om_bp.route("/api/monitoring/kpi", methods=["GET"])
@require_role("admin")
def api_monitoring_kpi():
    """A2 — Performance KPI daily data."""
    try:
        site_id = request.args.get("site_id", type=int)
        days = request.args.get("days", 30, type=int)
        start = request.args.get("start")
        end = request.args.get("end")

        conn = get_connection("om")
        try:
            wheres = []
            params: list = []

            if site_id:
                wheres.append("site_id = %s")
                params.append(site_id)
            if start:
                wheres.append("report_date >= %s")
                params.append(start)
            if end:
                wheres.append("report_date <= %s")
                params.append(end)

            where_sql = (" WHERE " + " AND ".join(wheres)) if wheres else ""
            order_sql = " ORDER BY report_date DESC, site_id"
            limit_sql = " LIMIT 500"

            cur = conn.cursor()
            cur.execute(
                f"SELECT site_id, report_date, actual_kwh, expected_kwh, "
                f"performance_ratio, availability_pct, yield_gap_kwh, yield_gap_usd "
                f"FROM performance_kpi_daily{where_sql}{order_sql}{limit_sql}",
                params,
            )
            rows = cur.fetchall()
            if _request_scope_llcs() is not None:
                rows = [r for r in rows if _site_visible(r["site_id"])]
            result = []
            for r in rows:
                result.append({
                    "site_id": r["site_id"],
                    "report_date": str(r["report_date"]),
                    "actual_kwh": float(r["actual_kwh"] or 0),
                    "expected_kwh": float(r["expected_kwh"] or 0),
                    "performance_ratio": float(r["performance_ratio"]) if r["performance_ratio"] else None,
                    "availability_pct": float(r["availability_pct"]) if r["availability_pct"] else None,
                    "yield_gap_kwh": float(r["yield_gap_kwh"] or 0),
                    "yield_gap_usd": float(r["yield_gap_usd"] or 0),
                })
            return jsonify(result)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        logger.exception("monitoring KPI query failed")
        return jsonify({"error": "query failed"}), 500
