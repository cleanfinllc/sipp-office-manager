"""terms_ingest blueprint — Capital & Finance ▸ Ingest Terms.

Upload API for Asset Terms AI ingestion. Documents are persisted to Google
Drive via the storage provider (the system avoids local file persistence —
local disk is only used as the multipart upload staging touchpoint, and the
bytes are buffered in memory then written straight to Drive).

Routes:
  POST /api/terms/ingest/upload                 multipart file or {drive_path}
  GET  /api/terms/ingest/documents              registry list (scope-filtered)
  GET  /api/terms/ingest/documents/<id>/proposals
  POST /api/terms/ingest/proposals/<id>         review: approved|rejected|edited
  POST /api/terms/ingest/apply                  batch apply approved -> DB + schedules
  GET  /api/terms/ingest/qa                     read-only verification payload
"""
from __future__ import annotations

import json
import threading

from flask import Blueprint, jsonify, request as flask_request
from core.auth import ACCESS_PORTFOLIO, require_role
from dashboard.scope import _request_scope_llcs

from db.connection import get_connection

terms_ingest_bp = Blueprint("terms_ingest", __name__)


def _scope_ok(project_co: str | None) -> bool:
    """Repo-scope guard: None project_co passes; otherwise must be in scope."""
    if not project_co:
        return True
    scope = _request_scope_llcs()
    return scope is None or project_co in scope


def _conn(db_key: str = "office_manager"):
    return get_connection(db_key)


# ── Background extraction (threaded; status persisted to the registry) ────────

def _run_extraction(doc_id: int) -> None:
    """Async pipeline: register -> extract (gemini) -> reconcile -> propose.

    Runs in a daemon thread so the upload request returns immediately and the
    review UI polls the document status.
    """
    import agents.terms_ingestion as ti
    try:
        with _conn() as conn:
            conn.execute(
                "UPDATE asset_terms_documents SET status='extracting' WHERE id=%s",
                (doc_id,))
        doc = ti.find_document(doc_id)
        if not doc:
            return
        data = ti.drive_read_bytes(doc.stored_path) if doc.stored_path else b""
        if not data:
            ti.update_doc_status(doc_id, "failed", "no source bytes")
            return
        ex = ti.extract_document(doc, data)
        rec = ti.reconcile_document(doc, ex, [])
        ti.propose_fields(doc, ex, rec)
    except Exception as exc:  # keep the doc row visible with the failure reason
        try:
            ti.update_doc_status(doc_id, "failed", f"{type(exc).__name__}: {exc}")
        except Exception:
            pass


# ── Routes ─────────────────────────────────────────────────────────────────────

@terms_ingest_bp.route("/api/terms/ingest/upload", methods=["POST"])
@require_role("finance", "admin", access=ACCESS_PORTFOLIO)
def api_terms_ingest_upload():
    """Accept either a multipart file upload or a Drive path.

    Multipart: form fields project_co (required), category, plus file data.
    Drive:     JSON {drive_path, project_co, category}.
    Uploaded bytes are written to Drive (never kept on local disk).
    """
    import agents.terms_ingestion as ti
    from core.providers.storage.factory import get_configured_store

    data = flask_request.get_json(silent=True) or {}
    if data.get("drive_path"):
        drive_path = data["drive_path"]
        project_co = (data.get("project_co") or "").strip()
        category = (data.get("category") or "ppa").strip()
        if not _scope_ok(project_co):
            return jsonify({"error": "Forbidden — LLC not permitted"}), 403
        try:
            store = get_configured_store()   # same store the ingestion agent reads
            blob = store.read_bytes(drive_path)
        except Exception as exc:
            return jsonify({"error": f"Drive read failed: {exc}"}), 400
        filename = drive_path.rsplit("/", 1)[-1] or "document.bin"
        try:
            doc_id = ti.register_document(
                project_co or "UNKNOWN", category, filename, blob,
                source="drive", stored_path=drive_path,
                mime_type="application/pdf" if filename.lower().endswith(".pdf") else None)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
    else:
        f = flask_request.files.get("file")
        if not f or not f.filename:
            return jsonify({"error": "no file in upload"}), 400
        project_co = (flask_request.form.get("project_co") or "").strip()
        category = (flask_request.form.get("category") or "ppa").strip()
        if not _scope_ok(project_co):
            return jsonify({"error": "Forbidden — LLC not permitted"}), 403
        blob = f.read()  # in-memory; no local persistence
        if not blob:
            return jsonify({"error": "empty file"}), 400
        filename = f.filename
        # Persist to Drive under the tenant's PDF base + Asset Terms subfolder
        try:
            store = get_configured_store()   # same store the ingestion agent reads
            base = "PDFs/Asset Terms/Contract Packs"
            drive_rel = f"{base}/{filename}"
            store.write_bytes(drive_rel, blob)
        except Exception as exc:
            return jsonify({"error": f"Drive write failed: {exc}"}), 500
        try:
            doc_id = ti.register_document(
                project_co or "UNKNOWN", category, filename, blob,
                source="upload", stored_path=drive_rel, mime_type=f.mimetype)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    threading.Thread(target=_run_extraction, args=(doc_id,), daemon=True).start()
    return jsonify({"status": "uploaded", "document_id": doc_id,
                    "stage": "extracting"}), 201


@terms_ingest_bp.route("/api/terms/ingest/documents", methods=["GET"])
@require_role("finance", "admin", "analyst", access=ACCESS_PORTFOLIO)
def api_terms_ingest_documents():
    scope = _request_scope_llcs()
    with _conn() as conn:
        rows = conn.execute(
            "SELECT d.*, "
            "(SELECT COUNT(*) FROM asset_terms_extractions e WHERE e.document_id=d.id) AS n_extractions, "
            "(SELECT COUNT(*) FROM asset_terms_field_proposals p WHERE p.document_id=d.id) AS n_proposals "
            "FROM asset_terms_documents d ORDER BY d.uploaded_at DESC LIMIT 200"
        ).fetchall()
        if scope is not None:
            rows = [dict(r) for r in rows if r["project_co"] in scope]
        else:
            rows = [dict(r) for r in rows]
    return jsonify(rows)


@terms_ingest_bp.route("/api/terms/ingest/documents/<int:doc_id>/proposals", methods=["GET"])
@require_role("finance", "admin", "analyst", access=ACCESS_PORTFOLIO)
def api_terms_ingest_proposals(doc_id):
    with _conn() as conn:
        doc = conn.execute(
            "SELECT * FROM asset_terms_documents WHERE id=%s", (doc_id,)).fetchone()
        if not doc:
            return jsonify({"error": "not found"}), 404
        if not _scope_ok(doc["project_co"]):
            return jsonify({"error": "Forbidden — LLC not permitted"}), 403
        rows = conn.execute(
            "SELECT * FROM asset_terms_field_proposals "
            "WHERE document_id=%s ORDER BY id", (doc_id,)).fetchall()
        ext = conn.execute(
            "SELECT * FROM asset_terms_extractions WHERE document_id=%s "
            "ORDER BY id DESC LIMIT 1", (doc_id,)).fetchone()
    return jsonify({
        "document": dict(doc),
        "extraction": dict(ext) if ext else None,
        "proposals": [dict(r) for r in rows],
    })


@terms_ingest_bp.route("/api/terms/ingest/proposals/<int:proposal_id>", methods=["POST"])
@require_role("finance", "admin", access=ACCESS_PORTFOLIO)
def api_terms_ingest_review(proposal_id):
    body = flask_request.get_json(force=True)
    status = body.get("status")  # approved | rejected | edited
    edited = body.get("edited_value")
    reviewer = getattr(flask_request, "remote_user", None) or "dashboard"
    if status not in ("approved", "rejected"):
        return jsonify({"error": "status must be approved or rejected"}), 400
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM asset_terms_field_proposals WHERE id=%s",
            (proposal_id,)).fetchone()
        if not row:
            return jsonify({"error": "not found"}), 404
        if not _scope_ok(row["project_co"]):
            return jsonify({"error": "Forbidden — LLC not permitted"}), 403
        if edited is not None:
            conn.execute(
                "UPDATE asset_terms_field_proposals SET proposed_value=%s WHERE id=%s",
                (json.dumps(edited), proposal_id))
        conn.execute(
            "UPDATE asset_terms_field_proposals SET status=%s, reviewed_by=%s, "
            "reviewed_at=NOW(), notes=%s WHERE id=%s",
            (status, reviewer, body.get("notes"), proposal_id))
    return jsonify({"status": "updated"})


@terms_ingest_bp.route("/api/terms/ingest/apply", methods=["POST"])
@require_role("finance", "admin", access=ACCESS_PORTFOLIO)
def api_terms_ingest_apply():
    body = flask_request.get_json(force=True) or {}
    doc_ids = body.get("document_ids") or []
    if not doc_ids:
        return jsonify({"error": "document_ids required"}), 400
    try:
        ids = [int(d) for d in doc_ids]
    except (TypeError, ValueError):
        return jsonify({"error": "document_ids must be integers"}), 400
    # Repo-scope guard. @require_role gates the ROLE; it says nothing about
    # WHICH LLCs this user may touch — without this an entitled-to-nothing
    # finance user could apply any document in the registry. Every document is
    # resolved and checked BEFORE any is applied: apply_proposals writes owner
    # tables in three databases and commits per document, so a check inside the
    # loop would leave earlier documents already written when a later one is
    # denied.
    with _conn() as conn:
        owners = {}
        for doc_id in ids:
            row = conn.execute(
                "SELECT id, project_co FROM asset_terms_documents WHERE id=%s",
                (doc_id,)).fetchone()
            if row:
                owners[int(row["id"])] = row["project_co"]
    missing = [i for i in ids if i not in owners]
    if missing:
        return jsonify({"error": "not found", "document_ids": missing}), 404
    denied = sorted(i for i, pc in owners.items() if not _scope_ok(pc))
    if denied:
        return jsonify({"error": "Forbidden — LLC not permitted",
                        "document_ids": denied}), 403
    import agents.terms_ingestion as ti
    results = {}
    for doc_id in ids:
        try:
            results[doc_id] = ti.apply_proposals(doc_id)
        except Exception as exc:
            results[doc_id] = {"error": f"{type(exc).__name__}: {exc}"}
    return jsonify({"applied": results})


@terms_ingest_bp.route("/api/terms/ingest/qa", methods=["GET"])
@require_role("finance", "admin", "analyst", access=ACCESS_PORTFOLIO)
def api_terms_ingest_qa():
    """Read-only verification: applied proposals -> owner-table row counts."""
    project_co = flask_request.args.get("llc", "") or None
    if project_co and not _scope_ok(project_co):
        return jsonify({"error": "Forbidden — LLC not permitted"}), 403
    import agents.terms_ingestion as ti
    return jsonify(ti.qa_check(project_co))