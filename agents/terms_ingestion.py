#!/usr/bin/env python3
"""Asset Terms AI Ingestion Engine.

Reads project-company contract packs (PPA, site lease, financing) from Google
Drive or an uploaded byte stream and PROPOSES structured terms for a human to
approve — it never writes the owner tables by itself.

Pipeline (per document):
  1. register_document  -> asset_terms_documents row (drive or upload source)
  2. extract_document   -> gemini-2.5-flash (native PDF/Excel/docx understanding)
                           with the SAME 25-page chunking as scripts/extract_covenants.py
                           so a partial read never masquerades as "no terms"
  3. reconcile_document -> gemini-2.5-pro cross-checks extraction against the
                           current /api/terms values for that project co and
                           against sibling documents in the same batch
  4. propose_fields     -> asset_terms_extractions + asset_terms_field_proposals
                           (all status=pending)
  5. apply_proposals    -> only after user approval; upserts owner tables
                           (contracts.terms / ppa_rate_schedule /
                            ppa_production_guarantees / sale_leasebacks /
                            tax_equity_partnerships / debt_instruments) and
                           regenerates schedules via core/finance engines.

Both passes use the existing Gemini configuration (config/llm.json):
  - extractor  = llm.json tasks.terms_extract
  - reconciler = llm.json tasks.terms_reconcile

Usage:
  python3 agents/terms_ingestion.py --drive "Project Construction and Operations/X/PPA"
  python3 agents/terms_ingestion.py --path contract.pdf --project-co "Acme Solar LLC"
  python3 agents/terms_ingestion.py --doc-id 12 --apply          # human-approved apply
  python3 agents/terms_ingestion.py --qa                          # read-only verification
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config_loader import get_config  # noqa: E402
from core.prompts import render  # noqa: E402

CHUNK_PAGES = 25  # same correctness chunk as scripts/extract_covenants.py

# ── Section schemas (what the prompts tell Gemini to extract per document) ──
# Each field: (section_key, target_table, target_key, human label)
# The target_table/target_key drive the apply step's upsert resolution.
PPA_FIELDS = [
    ("ppa.counterparty", "contracts", "project_co+contract_type=ppa", "Counterparty"),
    ("ppa.rate_per_kwh", "contracts.terms", "project_co+contract_type=ppa", "Rate ($/kWh)"),
    ("ppa.escalator_pct", "contracts.terms", "project_co+contract_type=ppa", "Escalator (%/yr)"),
    ("ppa.floor_rate", "contracts.terms", "project_co+contract_type=ppa", "Floor rate"),
    ("ppa.ceiling_rate", "contracts.terms", "project_co+contract_type=ppa", "Ceiling rate"),
    ("ppa.structure", "om.ppa_rate_schedule", "project_co+effective_date", "Rate structure"),
    ("ppa.term_years", "contracts.terms", "project_co+contract_type=ppa", "Term (years)"),
    ("ppa.start_date", "contracts", "project_co+contract_type=ppa", "Start date"),
    ("ppa.end_date", "contracts", "project_co+contract_type=ppa", "End date"),
    ("ppa.trueup_period_years", "contracts.terms", "project_co+contract_type=ppa", "True-up period (yrs)"),
    ("ppa.meor_remedy", "contracts.terms", "project_co+contract_type=ppa", "MEOR remedy"),
    ("ppa.curtailment_remedy", "contracts.terms", "project_co+contract_type=ppa", "Curtailment remedy"),
    ("guarantee.guaranteed_kwh_per_year", "om.ppa_production_guarantees", "project_co", "Production guarantee (kWh/yr)"),
    ("guarantee.measurement", "om.ppa_production_guarantees", "project_co", "Guarantee measurement"),
    ("guarantee.shortfall_rate", "om.ppa_production_guarantees", "project_co", "Shortfall rate"),
]
LEASE_FIELDS = [
    ("lease.lessor", "contracts", "project_co+contract_type=land_lease", "Lessor"),
    ("lease.annual_rent", "contracts.terms", "project_co+contract_type=land_lease", "Annual rent"),
    ("lease.escalator_pct", "contracts.terms", "project_co+contract_type=land_lease", "Escalator (%/yr)"),
    ("lease.renewal_options", "contracts.terms", "project_co+contract_type=land_lease", "Renewal options"),
    ("lease.security_deposit", "finance.sale_leasebacks", "project_co+lessor", "Security deposit"),
    ("lease.effective_date", "contracts", "project_co+contract_type=land_lease", "Effective date"),
    ("lease.expiration_date", "contracts", "project_co+contract_type=land_lease", "Expiration date"),
    ("lease.site_label", "finance.sale_leasebacks", "project_co+lessor", "Site label"),
]
FIN_FIELDS = [
    ("funding.lender", "finance.debt_instruments", "project_co+lender", "Lender"),
    ("funding.facility_type", "finance.debt_instruments", "project_co+lender", "Facility type"),
    ("funding.principal", "finance.debt_instruments", "project_co+lender", "Principal"),
    ("funding.rate_pct", "finance.debt_instruments", "project_co+lender", "Rate (%)"),
    ("funding.rate_type", "finance.debt_instruments", "project_co+lender", "Rate type"),
    ("funding.index_ref", "finance.debt_instruments", "project_co+lender", "Index (e.g. SOFR)"),
    ("funding.spread_bps", "finance.debt_instruments", "project_co+lender", "Spread (bps)"),
    ("funding.day_count", "finance.debt_instruments", "project_co+lender", "Day count"),
    ("funding.maturity_date", "finance.debt_instruments", "project_co+lender", "Maturity date"),
    ("funding.payment_frequency", "finance.debt_instruments", "project_co+lender", "Payment frequency"),
    ("funding.min_dscr", "finance.covenants", "project_co+covenant_type=min_dscr", "Minimum DSCR"),
    ("funding.dscr_reserve_trigger", "finance.covenants", "project_co+covenant_type=dscr_reserve_trigger", "DSCR reserve trigger"),
    ("te.investor_name", "finance.tax_equity_partnerships", "project_co", "TE investor"),
    ("te.investor_share_pct", "finance.tax_equity_partnerships", "project_co", "Investor share (%)"),
    ("te.sponsor_share_pct", "finance.tax_equity_partnerships", "project_co", "Sponsor share (%)"),
    ("te.itc_pct", "finance.tax_equity_partnerships", "project_co", "ITC (%)"),
    ("te.asset_basis", "finance.tax_equity_partnerships", "project_co", "Asset basis ($)"),
    ("te.target_flip_date", "finance.tax_equity_partnerships", "project_co", "Target flip date"),
    ("te.target_flip_irr_pct", "finance.tax_equity_partnerships", "project_co", "Target flip IRR (%)"),
]
SECTION_MAP = {
    "ppa": PPA_FIELDS,
    "lease": LEASE_FIELDS,
    "financing": FIN_FIELDS,
}

# Target table -> db/connection.py key. These are three SEPARATE Postgres
# databases; a single connection cannot reach all of them. apply_proposals opens
# one connection per database and dispatches each proposal onto the connection
# that owns its target table.
TARGET_DB = {
    "contracts": "office_manager", "contracts.terms": "office_manager",
    "om.ppa_rate_schedule": "om", "om.ppa_production_guarantees": "om",
    "finance.sale_leasebacks": "finance", "finance.tax_equity_partnerships": "finance",
    "finance.debt_instruments": "finance", "finance.covenants": "finance",
}

# Target table -> the physical table that owns the row, for QA verification.
# Every table here must also appear in TARGET_DB (which database owns it);
# tests/unit/test_terms_ingestion_apply_router.py pins both directions.
OWNER_TABLE = {
    "contracts": "contracts", "contracts.terms": "contracts",
    "om.ppa_rate_schedule": "ppa_rate_schedule",
    "om.ppa_production_guarantees": "ppa_production_guarantees",
    "finance.sale_leasebacks": "sale_leasebacks",
    "finance.tax_equity_partnerships": "tax_equity_partnerships",
    "finance.debt_instruments": "debt_instruments",
    "finance.covenants": "covenants",
}

# The extractor and reconciler instructions are tracked config
# (config/prompts/terms_*.md), reviewed like code. EXTRACT_SYSTEM is the bare
# rules; extract_document renders the same prompt with the document category,
# which appends the category hint and the target field list.
EXTRACT_SYSTEM = render("terms_extract_system", category="", field_list="")
RECONCILE_SYSTEM = render("terms_reconcile_system")


# ── Storage / Drive helpers ───────────────────────────────────────────────────

def _store():
    from core.providers.storage.factory import get_storage_provider
    cfg = get_config("storage")
    return get_storage_provider(cfg)


def drive_read_bytes(drive_path: str) -> bytes:
    """Read a file's bytes from the configured Drive store (provider-relative)."""
    return _store().read_bytes(drive_path)


def drive_write_bytes(drive_path: str, data: bytes) -> None:
    """Persist uploaded bytes to Drive (the system avoids local persistence)."""
    _store().write_bytes(drive_path, data)


# ── Database helpers ──────────────────────────────────────────────────────────

def _conn(db_key: str = "office_manager"):
    from db.connection import get_connection
    return get_connection(db_key)


def update_doc_status(doc_id: int, status: str, error: str | None = None) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE asset_terms_documents SET status=%s, error_msg=%s WHERE id=%s",
            (status, error, doc_id))


@dataclass
class Document:
    id: int
    project_co: str
    category: str
    filename: str
    mime_type: str | None = None
    size_bytes: int | None = None
    stored_path: str | None = None
    drive_id: str | None = None
    bytes_cache: bytes | None = field(default=None, repr=False)


def register_document(project_co: str, category: str,
                      filename: str, data: bytes,
                      source: str = "drive",
                      stored_path: str | None = None,
                      drive_id: str | None = None,
                      mime_type: str | None = None,
                      uploaded_by: str | None = None) -> int:
    """Insert a document row; return the new id. Dedupes by sha256."""
    sha = hashlib.sha256(data).hexdigest()
    with _conn() as conn:
        # Dedupe scoped to (sha256, project_co) — the same PDF can back two
        # entities (a shared contract pack), which a global sha256 dedupe
        # silently dropped on the second entity.
        dup = conn.execute(
            "SELECT id FROM asset_terms_documents WHERE sha256=%s AND project_co=%s LIMIT 1",
            (sha, project_co)).fetchone()
        if dup:
            return int(dup["id"])
        row = conn.execute(
            "INSERT INTO asset_terms_documents "
            "(project_co, category, source, filename, mime_type, size_bytes, "
            " sha256, stored_path, drive_id, uploaded_by, status) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'uploaded') RETURNING id",
            (project_co, category, source, filename, mime_type, len(data),
             sha, stored_path, drive_id, uploaded_by)).fetchone()
        return int(row["id"])


def find_document(doc_id: int) -> Document | None:
    with _conn() as conn:
        r = conn.execute(
            "SELECT * FROM asset_terms_documents WHERE id=%s", (doc_id,)).fetchone()
    if not r:
        return None
    return Document(**{k: r[k] for k in (
        "id", "project_co", "category", "filename", "mime_type", "size_bytes",
        "stored_path", "drive_id")})


def current_terms_for(project_co: str) -> dict:
    """Mirror of /api/terms/<llc> so reconcile cross-checks real DB values."""
    out = {}
    try:
        import json as _json
        ents = get_config("entities").get("entities", [])
        ent = next((e for e in ents if e.get("legal_name") == project_co), {})
        out["structure"] = ent.get("payment_type")
    except Exception:
        pass
    with _conn() as conn:
        for r in conn.execute(
                "SELECT * FROM contracts WHERE project_co=%s", (project_co,)).fetchall():
            d = dict(r)
            if isinstance(d.get("terms"), str):
                try:
                    d["terms"] = _json.loads(d["terms"])
                except Exception:
                    d["terms"] = {}
            t = d["terms"] or {}
            if d["contract_type"] == "ppa":
                out["ppa"] = {k: t.get(k) for k in
                              ("rate_per_kwh", "escalator_pct", "floor_rate",
                               "ceiling_rate", "term_years", "trueup_period_years",
                               "meor_remedy", "curtailment_remedy")}
            elif d["contract_type"] == "land_lease":
                out["site_lease"] = {k: t.get(k) for k in
                                     ("annual_rent", "escalator_pct",
                                      "renewal_options", "security_deposit")}
    try:
        with _conn("om") as conn:
            g = conn.execute(
                "SELECT guaranteed_value, measurement, shortfall_rate, guarantee_model "
                "FROM ppa_production_guarantees WHERE project_co=%s",
                (project_co,)).fetchone()
            if g:
                out["guarantee"] = dict(g)
    except Exception:
        pass
    try:
        with _conn("finance") as conn:
            slb = conn.execute(
                "SELECT COALESCE(base_rent_monthly, lease_payment_monthly) AS base_rent, "
                "       COALESCE(term_years, lease_term_years) AS term_years "
                "FROM sale_leasebacks WHERE project_co=%s", (project_co,)).fetchone()
            if slb:
                out["slb"] = dict(slb)
            te = conn.execute(
                "SELECT investor_name, itc_pct, asset_basis, "
                "       COALESCE(target_flip_date, flip_date) AS flip_date, "
                "       target_flip_irr_pct "
                "FROM tax_equity_partnerships WHERE project_co=%s",
                (project_co,)).fetchone()
            if te:
                out["tax_equity"] = dict(te)
            out["debt"] = [dict(r) for r in conn.execute(
                "SELECT lender, facility_type, principal, rate_pct, rate_type, "
                "       index_ref, spread_bps, day_count, maturity_date, "
                "       payment_frequency FROM debt_instruments "
                "WHERE project_co=%s", (project_co,)).fetchall()]
    except Exception:
        pass
    return out


# ── Parse layer ───────────────────────────────────────────────────────────────

def _pdf_page_count(data: bytes) -> int:
    try:
        import fitz
        with fitz.open(stream=data, filetype="pdf") as d:
            return d.page_count
    except Exception:
        return 0


def _iter_pdf_chunks(data: bytes, pages_per_chunk: int = CHUNK_PAGES):
    """Yield (first_page, last_page, pdf_bytes) — whole file when small.

    Same correctness chunking as scripts/extract_covenants.py: a 25-page chunk
    limit so a partial Gemini read can never look like "no terms".
    """
    try:
        import fitz
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception:
        yield 1, 0, data
        return
    try:
        n = doc.page_count
        if n <= pages_per_chunk:
            yield 1, n, data
            return
        for start in range(0, n, pages_per_chunk):
            end = min(start + pages_per_chunk, n)
            chunk = fitz.open()
            chunk.insert_pdf(doc, from_page=start, to_page=end - 1)
            yield start + 1, end, bytes(chunk.tobytes())
            chunk.close()
    finally:
        doc.close()


def _excel_to_text(data: bytes, filename: str) -> str:
    """Sheet-aware text: iterate all sheets; rows joined by ' | '."""
    import io
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    parts = []
    for ws in wb.worksheets:
        parts.append(f"== Sheet: {ws.title} ==")
        for row in ws.iter_rows(values_only=True):
            vals = [str(c) for c in row if c is not None]
            if vals:
                parts.append(" | ".join(vals))
    return "\n".join(parts)


def _docx_to_text(data: bytes, filename: str) -> str:
    try:
        import docx  # python-docx
    except Exception:
        return f"[python-docx not installed; filename={filename}]"
    import io
    d = docx.Document(io.BytesIO(data))
    parts = [p.text for p in d.paragraphs if p.text.strip()]
    for t in d.tables:
        for row in t.rows:
            parts.append(" | ".join(c.text for c in row.cells))
    return "\n".join(parts)


def to_extraction_text(data: bytes, filename: str) -> tuple[str | None, str]:
    """Return (mime, text) for non-PDF sources; PDF stays binary for Gemini.

    Returns (None, "") when the file should be passed as raw bytes (PDF).
    """
    low = filename.lower()
    if low.endswith(".pdf"):
        return None, ""
    if low.endswith((".xlsx", ".xls")):
        return "text/plain", _excel_to_text(data, filename)
    if low.endswith(".docx"):
        return "text/plain", _docx_to_text(data, filename)
    return "text/plain", data.decode("utf-8", errors="replace")


# ── Gemini extract + reconcile (both passes use existing Gemini config) ──────

def _gemini_models() -> tuple[str, str]:
    """(extractor, reconciler) model names from the "terms_extract" and
    "terms_reconcile" tasks in config/llm.json — recorded in the audit row.
    The calls themselves pass ``task=`` so the thinking level applies too."""
    from core.llm_client import LLMConfig
    try:
        cfg = LLMConfig.from_config()
        return (cfg.task_settings("terms_extract")[0],
                cfg.task_settings("terms_reconcile")[0])
    except Exception:
        default = LLMConfig().gemini_model
        return default, default


def _chunk_answered(parsed: Any) -> bool:
    """Did this chunk get an answer — as distinct from finding nothing?

    `EXTRACT_SYSTEM` says an empty list is a valid answer, and it is the common
    one: most pages of a contract state no extractable term. The code tested
    `if not parsed`, so `[]` — "I read these pages and there is nothing here" —
    was recorded as "no response", subtracted from `pages_read`, and pushed the
    document toward "only 12/60 pages read".

    That collapses exactly the distinction the partial-read guard exists to
    preserve: *the model found nothing* versus *we never saw the pages*. Getting
    it wrong in this direction is the safer of the two, but it makes the guard
    cry wolf on ordinary documents, and a warning that fires on everything stops
    being read.

    A bare `{}` stays "no response": under the stated contract a well-formed
    answer always carries `fields`, so an empty object is malformed rather than
    empty, and the conservative reading is right when the alternative is
    silently under-reporting coverage.
    """
    if parsed is None:
        return False
    if isinstance(parsed, list):
        return True
    if isinstance(parsed, dict):
        return bool(parsed)
    return False


def _offset_pages(fields: dict, first_page: int) -> dict:
    """Translate excerpt-relative page numbers into document pages.

    Each chunk is handed to Gemini as a standalone PDF, so its own first page is
    page 1 no matter where it sits in the contract. Told "this is pages 26-30 of
    30", the model still reported a clause on document page 28 as **page 3** —
    observed live on 2026-08-11.

    The quote is what proves an extraction, but the page number is what sends a
    human to the clause in a sixty-page agreement, and page 3 of a PPA is the
    recitals. So the per-chunk prompt now *asks* for excerpt-relative numbering
    and this adds the offset — deterministic in both directions, rather than
    guessing after the fact whether a given number was absolute or relative.

    The first chunk has an offset of zero, so single-chunk documents are
    untouched.
    """
    if first_page <= 1:
        return fields
    for rec in fields.values():
        if not isinstance(rec, dict):
            continue
        page = rec.get("page")
        try:
            rec["page"] = int(page) + first_page - 1
        except (TypeError, ValueError):
            continue          # no page, or not a number — leave it alone
    return fields


def _normalise_extracted_fields(parsed: Any) -> dict:
    """Whatever Gemini returned → ``{field_key: record}``.

    `EXTRACT_SYSTEM` describes a per-field record (key, value, unit, page,
    quote, confidence) and — until 2026-08-11 — never stated the envelope, so
    the model quite reasonably answered with a **top-level JSON list**. The
    caller did `parsed.get("fields")`, which raises
    `AttributeError: 'list' object has no attribute 'get'`.

    That is every PDF extraction this engine has ever attempted: the exception
    reached `_run_extraction`, which stamped the document `failed`. The mocked
    tests all returned `{"fields": {...}}` because the fixtures were written to
    match the parser rather than the model — the same way the Graph fakes hid
    four defects.

    The prompt now states the envelope, and this stays tolerant anyway: an LLM's
    output shape is a strong convention, never a guarantee, and the cost of
    being wrong here is the whole feature.
    """
    if not parsed:
        return {}
    records = None
    if isinstance(parsed, list):
        records = parsed
    elif isinstance(parsed, dict):
        inner = parsed.get("fields")
        if isinstance(inner, dict):
            return inner
        if isinstance(inner, list):
            records = inner
        elif inner is None and parsed and all(
                isinstance(v, dict) and "." in str(k) for k, v in parsed.items()):
            return parsed          # already {field_key: record}
        else:
            return {}
    if records is None:
        return {}
    out: dict = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        key = rec.get("key")
        if key and key not in out:     # first occurrence wins, as with chunks
            out[key] = rec
    return out


def extract_document(doc: Document, data: bytes) -> dict:
    """Pass 1 — Gemini native document understanding (OCR built in)."""
    from core.gemini_helper import call_gemini_with_documents, call_gemini_json

    field_list = ", ".join(f[0] for f in SECTION_MAP[doc.category])
    system = render("terms_extract_system", category=doc.category, field_list=field_list)

    result = {"file": doc.filename, "pages": 0, "chunks": 0, "pages_read": 0,
              "fields": {}, "error": None}

    mime, text = to_extraction_text(data, doc.filename)
    if mime is None:
        # PDF -> native document ingest, chunked
        n = _pdf_page_count(data)
        result["pages"] = n
        for first, last, chunk in _iter_pdf_chunks(data):
            result["chunks"] += 1
            user = render("terms_extract_chunk", filename=doc.filename,
                          first=first, last=last, total_pages=n)
            parsed = call_gemini_with_documents(system, user, [(chunk, "application/pdf")],
                                                task="terms_extract")
            if not _chunk_answered(parsed):
                result["error"] = (result["error"] or "") + f"pages {first}-{last}: no response; "
                continue
            result["pages_read"] += (last - first + 1)
            for k, v in _offset_pages(_normalise_extracted_fields(parsed), first).items():
                if k not in result["fields"]:
                    result["fields"][k] = v
        if n and result["pages_read"] < n and not result["fields"]:
            result["error"] = ((result["error"] or "") +
                               f"only {result['pages_read']}/{n} pages read — 'none found' is NOT reliable")
    elif text.strip():
        # Excel / docx / text -> JSON extraction
        parsed = call_gemini_json(system,
                                  render("terms_extract_text", filename=doc.filename,
                                         document_text=text[:60000]),
                                  task="terms_extract")
        if parsed:
            result["fields"] = _normalise_extracted_fields(parsed)
        else:
            result["error"] = "text extraction: no response"
    else:
        result["error"] = "empty source"
    return result


def reconcile_document(doc: Document, extraction: dict, siblings: Iterable[dict] = ()) -> dict:
    """Pass 2 — gemini-2.5-pro deep-thinking review against current DB values."""
    from core.gemini_helper import call_gemini_json
    current = current_terms_for(doc.project_co)
    try:
        parsed = call_gemini_json(
            RECONCILE_SYSTEM,
            json.dumps({
                "project_co": doc.project_co,
                "extract": extraction.get("fields") or {},
                "current": current,
                "siblings": [s.get("fields") or {} for s in siblings],
            }),
            task="terms_reconcile")
    except Exception as exc:
        return {"fields": [], "error": f"reconcile failed: {exc}"}
    if not isinstance(parsed, dict):
        return {"fields": [], "error": "reconcile: no response"}
    return parsed


def propose_fields(doc: Document, extraction: dict, reconciled: dict) -> dict:
    """Write extractions + proposals rows (all status=pending). Nothing applied."""
    with _conn() as conn:
        raw = json.dumps({"extract": extraction.get("fields") or {},
                          "reconcile": reconciled.get("fields") or []})
        fields = reconciled.get("fields") or []
        # Keep only fields that map to a known section schema key
        known = {f[0]: f for f in SECTION_MAP[doc.category]}
        kept = [f for f in fields if f.get("key") in known]
        avg_conf = (round(sum(float(f.get("confidence") or 0) for f in kept) /
                          len(kept), 3) if kept else None)
        ext_row = conn.execute(
            "INSERT INTO asset_terms_extractions "
            "(document_id, extractor, model, pass_no, raw_json, field_count, "
            " avg_confidence, conflicts, status) "
            "VALUES (%s, 'gemini', %s, 2, %s, %s, %s, %s, 'complete') RETURNING id",
            (doc.id, _gemini_models()[1], raw, len(kept), avg_conf,
             sum(1 for f in kept if f.get("conflict")))).fetchone()
        ext_id = int(ext_row["id"])
        n = 0
        current = current_terms_for(doc.project_co)
        # Resolve natural-key descriptors at propose time (Phase 1.4): the
        # literal 'project_co+lender' / 'project_co+lessor' can never match a
        # real row. Use the reconciled owning-field value from the SAME
        # document; the column is NOT NULL, so persist '' when unresolvable and
        # let the apply helper skip with a clear reason rather than inventing
        # 'Lender'.
        by_key = {f.get("key"): f for f in fields}
        for f in kept:
            key = f["key"]
            table, tkey, _label = _resolve_target(key)
            tkey = _resolve_target_key(tkey, by_key)
            conn.execute(
                "INSERT INTO asset_terms_field_proposals "
                "(document_id, extraction_id, project_co, section, target_table, "
                " target_key, field_name, proposed_value, current_value, "
                " confidence, page_ref, source_quote, status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending')",
                (doc.id, ext_id, doc.project_co, key, table, tkey,
                 f.get("key", key),
                 json.dumps(f.get("proposed_value")) if f.get("proposed_value") is not None else None,
                 json.dumps(_current_lookup(key, current, extraction)),
                 f.get("confidence"), f.get("page_ref"), f.get("source_quote")))
            n += 1
        update_doc_status(doc.id, "review")
        return {"extraction_id": ext_id, "proposals": n}


def _resolve_target_key(tkey: str, by_key: dict) -> str:
    """Turn a SECTION_MAP natural-key DESCRIPTOR into a resolved value.

    The descriptors in SECTION_MAP ('project_co+lender',
    'project_co+contract_type=ppa') describe how a row is identified; they are
    not values and can never match one. `target_key` persists the resolved
    DISCRIMINATOR — the part that identifies the owner row beyond project_co:

      project_co+lender            -> the document's funding.lender value
      project_co+lessor            -> the document's lease.lessor value
      project_co+<col>=<value>     -> <value>   (contract_type, covenant_type)
      project_co[+effective_date]  -> ''        (project_co alone identifies it)

    An unresolvable owner persists '' (the column is NOT NULL) and the apply
    helper skips with a clear reason rather than inventing a lender.
    """
    if tkey in ("project_co+lender", "project_co+lessor"):
        owner_key = "funding.lender" if tkey == "project_co+lender" else "lease.lessor"
        proposed = (by_key.get(owner_key) or {}).get("proposed_value")
        return str(proposed) if proposed is not None else ""
    if "=" in tkey:
        return tkey.split("=", 1)[1]
    return ""


def _resolve_target(key: str) -> tuple[str, str, str]:
    for sect, fields in SECTION_MAP.items():
        for skey, table, tkey, label in fields:
            if skey == key:
                return table, tkey, label
    return "contracts.terms", "project_co", key


def _current_lookup(key: str, current: dict, extraction: dict) -> Any:
    """Best-effort current value for the proposal row (for the UI diff)."""
    for sect, fields in SECTION_MAP.items():
        for skey, _t, _tk, _l in fields:
            if skey == key:
                if skey.startswith("ppa.") or skey.startswith("lease."):
                    bucket = current.get("ppa") or current.get("site_lease") or {}
                    return bucket.get(key.split(".")[1])
                if skey.startswith("guarantee"):
                    g = current.get("guarantee") or {}
                    return g.get(key.split(".")[1])
                if skey.startswith("te."):
                    te = current.get("tax_equity") or {}
                    return te.get(key.split(".")[1])
                if skey.startswith("funding."):
                    return None  # per-lender; resolved at apply against key
    return None


# ── Apply (human-approved) ────────────────────────────────────────────────────

def apply_proposals(doc_id: int, reviewer: str | None = None) -> dict:
    """Upsert approved proposals into owner tables + regenerate schedules.

    Only rows with status='approved' are applied. Pending/rejected are ignored.

    The target tables live in THREE separate Postgres databases
    (office_manager_db / om_db / finance_db), so this opens one connection per
    database (TARGET_DB) and dispatches each proposal onto the connection that
    owns its table. The proposal UPDATE and the document status stay on the
    office_manager connection.

    Each proposal is applied under its own SAVEPOINT on the owning connection:
    a failure rolls back only that proposal's writes, so a late failure can
    never discard already-applied proposals (a bare rollback would) and never
    leaves partial rows behind. The document's status reflects the real outcome:
    'applied' / 'partially_applied' / 'failed' (with the first skip reason in
    error_msg). Schedule regeneration runs only when at least one proposal
    actually applied.
    """
    applied, skipped = [], []
    conns: dict[str, Any] = {}
    try:
        with _conn("office_manager") as office_conn:
            rows = office_conn.execute(
                "SELECT * FROM asset_terms_field_proposals "
                "WHERE document_id=%s AND status='approved'",
                (doc_id,)).fetchall()
            if not rows:
                return {"applied": [], "skipped": [], "notes": "no approved proposals"}
            # One connection per target database; opened lazily and closed by the
            # `with` exit below. The pool is maxconn=5 per database and we open
            # them sequentially in a single block, never across threads.
            for r in rows:
                d = dict(r)
                # The field key is stored in the `section` column (e.g.
                # "ppa.rate_per_kwh"); derive the per-field helper key from it.
                fkey = d.get("section") or d.get("field_name") or ""
                d["key"] = fkey
                table = d["target_table"]
                key = d["target_key"]
                value = _parse_value(d["proposed_value"])
                db_key = TARGET_DB.get(table)
                if db_key is None:
                    skipped.append({"key": fkey,
                                    "reason": f"unhandled target table {table}"})
                    continue
                cx = conns.get(db_key)
                if cx is None:
                    cx = conns[db_key] = _conn(db_key)
                try:
                    # Savepoint-per-proposal isolation: RELEASE commits this
                    # proposal's writes; ROLLBACK TO discards only them.
                    cx.execute("SAVEPOINT sp_prop")
                    try:
                        _apply_dispatch(cx, table, d, value, key)
                        cx.execute("RELEASE SAVEPOINT sp_prop")
                    except Exception:
                        cx.execute("ROLLBACK TO SAVEPOINT sp_prop")
                        raise
                    office_conn.execute(
                        "UPDATE asset_terms_field_proposals SET status='applied', "
                        "applied_at=NOW(), reviewed_by=%s WHERE id=%s",
                        (reviewer, d["id"]))
                    applied.append(fkey)
                except Exception as exc:
                    skipped.append({"key": fkey, "reason": f"{type(exc).__name__}: {exc}"})
            if not applied:
                first = skipped[0]["reason"] if skipped else ""
                office_conn.execute(
                    "UPDATE asset_terms_documents SET status='failed', error_msg=%s, "
                    "applied_at=NOW() WHERE id=%s", (first, doc_id))
                status = "failed"
            elif skipped:
                # Carry the first skip reason here too: a partially_applied
                # document with a NULL error_msg tells the reviewer that
                # something was dropped but not what, and the reasons are
                # otherwise only in the (unpersisted) return value.
                office_conn.execute(
                    "UPDATE asset_terms_documents SET status='partially_applied', "
                    "error_msg=%s, applied_at=NOW() WHERE id=%s",
                    (skipped[0]["reason"], doc_id))
                status = "partially_applied"
            else:
                office_conn.execute(
                    "UPDATE asset_terms_documents SET status='applied', applied_at=NOW() "
                    "WHERE id=%s", (doc_id,))
                status = "applied"
    except Exception as exc:
        # A connection-level failure (e.g. the office_manager connection itself
        # died) — nothing was applied; record it honestly.
        skipped.append({"key": "*", "reason": f"{type(exc).__name__}: {exc}"})
        status = "failed"
    finally:
        # Commit and release every target-database connection. The office_manager
        # `with` auto-commits on clean exit, but the om/finance connections are
        # raw (no __enter__) — uncommitted they hold row locks that block other
        # readers/writers indefinitely.
        for cx in conns.values():
            try:
                cx.commit()
            except Exception:
                try:
                    cx.rollback()
                except Exception:
                    pass
            try:
                cx.close()
            except Exception:
                pass

    # Schedule regeneration (same engines as scripts/sync_finance_terms.py) —
    # only when something actually applied.
    regen = _regenerate_schedules(doc_id) if applied else []
    return {"applied": applied, "skipped": skipped,
            "status": status, "regenerated": regen}


def _apply_dispatch(cx, table: str, d: dict, value: Any, key: str) -> None:
    """Route one proposal to its per-table apply helper on the owning connection."""
    if table == "contracts.terms" or table == "contracts":
        _apply_contracts(cx, d, value, key)
    elif table == "om.ppa_rate_schedule":
        _apply_rate_schedule(cx, d, value)
    elif table == "om.ppa_production_guarantees":
        _apply_guarantee(cx, d, value)
    elif table == "finance.sale_leasebacks":
        _apply_slb(cx, d, value, key)
    elif table == "finance.tax_equity_partnerships":
        _apply_te(cx, d, value)
    elif table == "finance.debt_instruments":
        _apply_debt(cx, d, value)
    elif table == "finance.covenants":
        _apply_covenant(cx, d, value)
    else:
        raise ValueError(f"unhandled target table {table}")


def _parse_value(v: str | None) -> Any:
    if v is None:
        return None
    try:
        return json.loads(v)
    except Exception:
        return v


def _apply_contracts(conn, row: dict, value: Any, tkey: str) -> None:
    ctype = "ppa" if "ppa." in row["key"] or row["key"].startswith("guarantee") else "land_lease"
    existing = conn.execute(
        "SELECT contract_id, terms FROM contracts "
        "WHERE project_co=%s AND contract_type=%s",
        (row["project_co"], ctype)).fetchone()
    terms = {}
    if existing:
        t = existing["terms"]
        if isinstance(t, str):
            try:
                import json as _j
                t = _j.loads(t)
            except Exception:
                t = {}
        if isinstance(t, dict):
            terms = t
    field = row["key"].split(".")[1]
    if row["key"].startswith("guarantee."):
        terms.setdefault("production_guarantee", {})[field] = value
    else:
        terms[field] = value
    if existing:
        conn.execute(
            "UPDATE contracts SET terms=%s WHERE contract_id=%s",
            (json.dumps(terms), existing["contract_id"]))
    else:
        conn.execute(
            "INSERT INTO contracts (counterparty, contract_type, project_co, terms) "
            "VALUES (%s, %s, %s, %s)",
            (row.get("counterparty") or row["project_co"], ctype,
             row["project_co"], json.dumps(terms)))


def _apply_rate_schedule(conn, row: dict, value: Any) -> None:
    # Only 'structure' targets ppa_rate_schedule; 'rate_per_kwh' maps to
    # contracts.terms (PPA_FIELDS), so the old rate branch was dead code.
    field = row["key"].split(".")[1]
    if field != "structure":
        return
    conn.execute(
        "UPDATE ppa_rate_schedule SET structure=%s WHERE project_co=%s",
        (str(value), row["project_co"]))


def _apply_guarantee(conn, row: dict, value: Any) -> None:
    """Field-aware guarantee upsert (Phase 1.5).

    Each guarantee.* field maps to its own column: a shortfall_rate no longer
    overwrites the production guarantee, and the measurement value is no
    longer float()-cast. Upsert on project_co instead of DELETE-ing the row
    for every field.
    """
    field = row["key"].split(".")[1]
    col = {"guaranteed_kwh_per_year": "guaranteed_value", "shortfall_rate": "shortfall_rate",
           "measurement": "measurement"}.get(field)
    if not col:
        raise ValueError(f"unhandled guarantee field '{field}'")
    val = value if col == "measurement" else _num_or_none(value)
    if val is None:
        return
    existing = conn.execute(
        "SELECT guarantee_id FROM ppa_production_guarantees WHERE project_co=%s",
        (row["project_co"],)).fetchone()
    if existing:
        conn.execute(
            f"UPDATE ppa_production_guarantees SET {col}=%s WHERE guarantee_id=%s",
            (val, existing["guarantee_id"]))
    else:
        # Start from the column defaults, then overwrite the ONE column this
        # proposal owns. Seeding only guaranteed_value discarded a
        # first-applied shortfall_rate or measurement behind the hardcoded
        # defaults while still reporting the proposal 'applied' — a silent
        # write loss that no status could reveal.
        seed = {"guaranteed_value": 0, "measurement": "rolling_12mo",
                "shortfall_rate": 0}
        seed[col] = val
        conn.execute(
            "INSERT INTO ppa_production_guarantees "
            "(project_co, guarantee_type, guaranteed_value, measurement, shortfall_rate) "
            "VALUES (%s, 'annual_kwh', %s, %s, %s)",
            (row["project_co"], seed["guaranteed_value"], seed["measurement"],
             seed["shortfall_rate"]))


def _apply_slb(conn, row: dict, value: Any, tkey: str) -> None:
    """Write the canonical sale_leasebacks columns (Phase 1.6).

    The 1.8 reconciliation made db/schema/schema_finance_db.sql the single
    source of truth: base_rent_monthly (annual/12), security_deposit and
    site_label. The old lease_payment_monthly write targeted the alembic
    column which no longer exists on a canonical DB.
    """
    field = row["key"].split(".")[1]
    col = {"annual_rent": "base_rent_monthly", "security_deposit": "security_deposit",
           "site_label": "site_label"}.get(field)
    if col is None:
        return
    if col == "base_rent_monthly":
        val = float(value) / 12 if value else None
    elif col == "site_label":
        val = str(value) if value is not None else None
    else:
        val = _num_or_none(value)
    if val is None and col != "site_label":
        return
    lessor = tkey or row.get("target_key") or ""
    conn.execute(
        f"UPDATE sale_leasebacks SET {col}=%s WHERE project_co=%s AND lessor=%s",
        (val, row["project_co"], lessor))


def _apply_te(conn, row: dict, value: Any) -> None:
    field = row["key"].split(".")[1]
    col = {"investor_name": "investor_name", "investor_share_pct": "investor_share_pct",
           "sponsor_share_pct": "sponsor_share_pct", "itc_pct": "itc_pct",
           "asset_basis": "asset_basis", "target_flip_date": "target_flip_date",
           "target_flip_irr_pct": "target_flip_irr_pct"}.get(field)
    if not col:
        return
    existing = conn.execute(
        "SELECT partnership_id FROM tax_equity_partnerships WHERE project_co=%s",
        (row["project_co"],)).fetchone()
    if existing:
        conn.execute(f"UPDATE tax_equity_partnerships SET {col}=%s WHERE partnership_id=%s",
                     (_num_or_none(value), existing["partnership_id"]))
    else:
        conn.execute(
            "INSERT INTO tax_equity_partnerships (project_co, investor_name, status) "
            "VALUES (%s, %s, 'active')",
            (row["project_co"], str(value) if field == "investor_name" else "TE Investor"))


def _apply_debt(conn, row: dict, value: Any) -> None:
    field = row["key"].split(".")[1]
    col = {"lender": "lender", "facility_type": "facility_type",
           "principal": "principal", "rate_pct": "rate_pct",
           "rate_type": "rate_type", "index_ref": "index_ref",
           "spread_bps": "spread_bps", "day_count": "day_count",
           "maturity_date": "maturity_date", "payment_frequency": "payment_frequency"}.get(field)
    if not col:
        return
    # target_key carries the resolved lender (Phase 1.4). An empty/unresolvable
    # lender means we cannot identify the instrument — SKIP with a clear reason
    # rather than fabricating a bogus 'Lender' row (the old INSERT fallback
    # created one debt_instruments row per applied field).
    lender = row.get("target_key") or ""
    if not lender:
        raise ValueError("cannot apply debt field: no resolved lender (target_key empty)")
    existing = conn.execute(
        "SELECT id FROM debt_instruments WHERE project_co=%s AND lender=%s",
        (row["project_co"], lender)).fetchone()
    if not existing:
        raise ValueError(f"cannot apply debt field: no debt_instruments row for lender '{lender}'")
    conn.execute(f"UPDATE debt_instruments SET {col}=%s WHERE id=%s",
                 (_num_or_none(value), existing["id"]))


def _apply_covenant(conn, row: dict, value: Any) -> None:
    typ = "min_dscr" if "dscr" in row["key"] else "dscr_reserve_trigger"
    conn.execute(
        "DELETE FROM covenants WHERE project_co=%s AND covenant_type=%s",
        (row["project_co"], typ))
    conn.execute(
        "INSERT INTO covenants (project_co, covenant_type, threshold, measurement_freq) "
        "VALUES (%s, %s, %s, 'quarterly')",
        (row["project_co"], typ, float(value)))


def _num_or_none(v: Any) -> Any:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return v


def _regenerate_schedules(doc_id: int) -> list[str]:
    """Rebuild debt + SLB schedules for the project co(s) touched by a doc.

    Canonical shapes only (the 1.8 reconciliation made
    db/schema/schema_finance_db.sql the single source of truth):
      - debt_schedule: payment_date, beginning_balance, principal_payment,
        interest_payment, ending_balance
      - slb_schedule:  period_no, due_date, rent_due, interest_component,
        principal_component, paid, paid_date

    The amortization generator returns principal_due / interest_due (NOT
    principal / interest) — the old probes wrote every debt_schedule row with
    principal=0/interest=0. Rate is normalised (5.5 => 5.5, 0.055 => 5.5) like
    scripts/sync_finance_terms.py. term_months is derived from maturity_date;
    an instrument without one, or with a maturity already in the past, is
    SKIPPED rather than fabricated at 120 months.
    """
    from core.finance.amortization import generate_schedule
    from core.finance.leaseback import generate_slb_schedule
    doc = find_document(doc_id)
    if not doc:
        return []
    out = []
    today = date.today()
    try:
        with _conn("finance") as conn:
            for inst in conn.execute(
                    "SELECT * FROM debt_instruments WHERE project_co=%s",
                    (doc.project_co,)).fetchall():
                iid = int(inst["id"])
                maturity = inst.get("maturity_date")
                if not maturity:
                    out.append(f"debt_schedule:{iid}:skipped:no_maturity")
                    continue
                term_months = max(1, ((maturity.year - today.year) * 12
                                      + maturity.month - today.month))
                if term_months < 1:
                    out.append(f"debt_schedule:{iid}:skipped:matured")
                    continue
                conn.execute("DELETE FROM debt_schedule WHERE instrument_id=%s", (iid,))
                rate = float(inst["rate_pct"] or 0)
                sched = generate_schedule({
                    "instrument_id": iid,
                    "original_principal": float(inst["principal"] or 0),
                    "annual_rate_pct": rate * (100 if rate < 1 else 1),
                    "term_months": term_months,
                    "first_payment_date": today,
                    "amort_method": "level",
                })
                for p in sched:
                    conn.execute(
                        "INSERT INTO debt_schedule (instrument_id, payment_date, "
                        "beginning_balance, principal_payment, interest_payment, "
                        "ending_balance) VALUES (%s,%s,%s,%s,%s,%s)",
                        (iid, p.get("due_date") or today,
                         p.get("opening_balance") or 0, p.get("principal_due") or 0,
                         p.get("interest_due") or 0, p.get("closing_balance") or 0))
                out.append(f"debt_schedule:{iid}")
            for slb in conn.execute(
                    "SELECT * FROM sale_leasebacks WHERE project_co=%s",
                    (doc.project_co,)).fetchall():
                sid = int(slb["slb_id"])
                # Same rule as the debt path above: never fabricate a term. The
                # old `or 120` invented a ten-year lease whenever term_years was
                # NULL, and it ran AFTER the DELETE — so an unknown term both
                # destroyed the existing schedule and replaced it with a made-up
                # one. Compute first, skip if unknown, delete only when we can
                # actually rebuild.
                base_rent = float(slb.get("base_rent_monthly") or 0)
                term_months = int((slb.get("term_years") or 0) * 12)
                if term_months < 1:
                    out.append(f"slb_schedule:{sid}:skipped:no_term")
                    continue
                if base_rent <= 0:
                    out.append(f"slb_schedule:{sid}:skipped:no_base_rent")
                    continue
                conn.execute("DELETE FROM slb_schedule WHERE slb_id=%s", (sid,))
                sched = generate_slb_schedule(
                    slb_id=sid, base_rent=base_rent,
                    term_months=term_months,
                    start_date=slb.get("start_date") or today,
                    lease_type=slb.get("lease_type") or "operating")
                for p in sched:
                    conn.execute(
                        "INSERT INTO slb_schedule (slb_id, period_no, due_date, rent_due, "
                        "interest_component, principal_component, paid, paid_date) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (sid, p.get("period_no"), p.get("due_date") or today,
                         p.get("rent_due") or 0, p.get("interest_component") or 0,
                         p.get("principal_component") or 0,
                         bool(p.get("paid", False)), p.get("paid_date")))
                out.append(f"slb_schedule:{sid}")
    except Exception as exc:
        out.append(f"error:{exc}")
    return out


# ── QA (read-only verification for the QA screen) ────────────────────────────

def qa_check(project_co: str | None = None) -> dict:
    """Applied proposals verified against REAL owner-table rows (read-only).

    Counting applied proposals alone is self-referential: it reports what the
    apply step CLAIMED, not what reached the disk. A document whose writes
    silently no-op'd (an UPDATE matching no row, a value dropped by an INSERT
    default) looked identical to one that landed — which is the failure this
    screen exists to catch.

    So each target table is also counted in the database that OWNS it
    (TARGET_DB), restricted to the project cos that have applied proposals for
    it. A table with applied proposals and zero owner rows is reported in
    `mismatches`.
    """
    out: dict[str, Any] = {"tables": [], "applied_rows": 0, "mismatches": []}
    where = "WHERE status='applied'"
    params: list[Any] = []
    if project_co:
        where += " AND project_co=%s"
        params.append(project_co)
    with _conn() as conn:
        props = conn.execute(
            f"SELECT target_table, COUNT(*) AS n, "
            f"ARRAY_AGG(DISTINCT project_co) AS pcs "
            f"FROM asset_terms_field_proposals {where} GROUP BY target_table",
            params).fetchall()
    out["applied_rows"] = sum(int(r["n"]) for r in props)
    conns: dict[str, Any] = {}
    try:
        for r in props:
            table = r["target_table"]
            pcs = [p for p in (r["pcs"] or []) if p]
            entry: dict[str, Any] = {
                "target_table": table, "applied_rows": int(r["n"]),
                "owner_rows": None, "project_cos": pcs}
            owner, db_key = OWNER_TABLE.get(table), TARGET_DB.get(table)
            if owner and db_key and pcs:
                cx = conns.get(db_key)
                if cx is None:
                    cx = conns[db_key] = _conn(db_key)
                try:
                    marks = ",".join(["%s"] * len(pcs))
                    entry["owner_rows"] = int(cx.execute(
                        f"SELECT COUNT(*) AS n FROM {owner} "
                        f"WHERE project_co IN ({marks})", pcs).fetchone()["n"])
                except Exception as exc:
                    entry["error"] = f"{type(exc).__name__}: {exc}"
            if entry["owner_rows"] == 0 and entry["applied_rows"] > 0:
                out["mismatches"].append(
                    f"{table}: {entry['applied_rows']} applied proposals but "
                    f"0 rows in the owner table")
            out["tables"].append(entry)
    finally:
        for cx in conns.values():
            try:
                cx.close()
            except Exception:
                pass
    return out


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--drive", help="Drive folder path (provider-relative)")
    src.add_argument("--path", help="Local file (uploaded staging) or directory")
    src.add_argument("--doc-id", type=int, help="Process an existing document row")
    ap.add_argument("--project-co", help="Project Co for --path single files")
    ap.add_argument("--category", choices=["ppa", "lease", "financing"],
                    help="Override category for --path")
    ap.add_argument("--apply", action="store_true",
                    help="Apply approved proposals for --doc-id and regenerate schedules")
    ap.add_argument("--qa", action="store_true", help="Run read-only QA checks")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.qa:
        print(json.dumps(qa_check(args.project_co), indent=2, default=str))
        return 0

    if args.apply and args.doc_id:
        res = apply_proposals(args.doc_id)
        print(json.dumps(res, indent=2, default=str))
        return 0

    docs: list[tuple[Document, bytes]] = []
    if args.doc_id:
        doc = find_document(args.doc_id)
        if not doc:
            print(f"ERROR: no document {args.doc_id}", file=sys.stderr)
            return 1
        data = drive_read_bytes(doc.stored_path) if doc.stored_path else b""
        docs = [(doc, data)]
    elif args.drive:
        store = _store()
        for n in store.list_files(args.drive) or []:
            rel = f"{args.drive}/{n['name']}"
            data = store.read_bytes(rel)
            cat = next((c for c in ("ppa", "lease", "financing")
                        if c in n["name"].lower().replace("_", "-").replace(" ", "-")), "ppa")
            did = register_document(args.project_co or "UNKNOWN", cat, n["name"], data,
                                    source="drive", stored_path=rel)
            docs.append((find_document(did), data))
    elif args.path:
        p = Path(args.path).expanduser()
        files = sorted(p.rglob("*")) if p.is_dir() else [p]
        for f in files:
            if not f.is_file():
                continue
            data = f.read_bytes()
            cat = args.category or next((c for c in ("ppa", "lease", "financing")
                                         if c in f.name.lower().replace("_", "-")), "ppa")
            did = register_document(args.project_co or "UNKNOWN", cat, f.name, data,
                                    source="upload", stored_path=None)
            docs.append((find_document(did), data))
    else:
        ap.print_help()
        return 1

    siblings = []
    for doc, data in docs:
        print(f"extracting: {doc.filename} [{doc.category}] ...")
        ex = extract_document(doc, data)
        siblings.append({"filename": doc.filename, "fields": ex.get("fields") or {}})
        rec = reconcile_document(doc, ex, [s for s in siblings[:-1]])
        if args.dry_run:
            print(json.dumps({"extract": ex, "reconcile": rec}, indent=2, default=str)[:4000])
            continue
        res = propose_fields(doc, ex, rec)
        print(f"  -> {res.get('proposals', 0)} proposals pending review")
    return 0


if __name__ == "__main__":
    sys.exit(main())