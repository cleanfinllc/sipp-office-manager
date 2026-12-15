"""
step2_parse.py — Step 2 of the AP Checker pipeline.

For each invoice with status='fetched':
  - Extracts text from the PDF using pdfplumber
  - Sends the text to Gemini for structured field extraction
  - Updates the invoices table with extracted fields and status='pending_approval'
    (or 'error'). Approval happens via the dashboard's AP Console.

Folder routing intentionally happens later — in step 4 (check-closeout) — where it
has the actual folder list and the approved-by-user signal. This avoids the prior
double-routing (step 2 then step 4) that wasted Gemini calls and DB writes.

Usage:
    python scripts/step2_parse.py [--invoice-id N] [--retry-errors] [--dry-run]

Options:
    --invoice-id N    Process only invoice with DB id=N
    --retry-errors    Re-attempt invoices that previously failed (status='error')
    --dry-run         Extract fields but don't write to DB
"""

import argparse
import base64
import json
import structlog
import sys
from datetime import datetime, timezone

from _common import (
    ap_config_path, extract_pdf_text as _extract_text,
    get_or_default_store, cleanup_tempfile,
    PARSEABLE_STATUSES, sql_in, validate_vendor_name, find_duplicate,
)
from db_init import init_db, open_db, save_db

from core.gemini_helper import call_gemini_json, call_gemini_with_images
from core.money import parse_amount, parse_date
from core.prompts import render

logger = structlog.get_logger(__name__)

# ── PDF text extraction ───────────────────────────────────────────────────────
# Delegated to _common.extract_pdf_text; thin wrapper kept for callers below.

def extract_pdf_text(path: str, max_pages: int = 10) -> str:
    return _extract_text(path, max_pages=max_pages)

# ── LLM extraction ────────────────────────────────────────────────────────────

# The extraction instructions are tracked config:
# config/prompts/ap_invoice_extract_system.md and ap_invoice_extract.md.

#: What of a long invoice goes to the model. The first 6000 characters used to
#: be all of it, so a multi-page invoice's total — which sits at the END — was
#: never seen and amount_due came back null or a subtotal. Head carries the
#: vendor / number / dates, tail carries the totals.
_HEAD_CHARS = 5000
_TAIL_CHARS = 3000


def excerpt_for_llm(text: str, head: int = _HEAD_CHARS, tail: int = _TAIL_CHARS) -> str:
    """The head and tail of ``text`` when it is longer than ``head + tail``."""
    if len(text) <= head + tail:
        return text
    return text[:head] + "\n[... middle of document omitted ...]\n" + text[-tail:]


def call_llm(config: dict, invoice_text: str) -> dict | None:
    """Extract invoice fields via Gemini. Returns parsed dict or None on failure."""
    llcs = "\n".join(f"- {llc}" for llc in config.get("llcs", []))
    system = render("ap_invoice_extract_system")
    user = render("ap_invoice_extract", llcs=llcs, invoice_text=excerpt_for_llm(invoice_text))
    return call_gemini_json(system, user, retries=2)

def call_llm_vision(config: dict, pdf_path: str) -> dict | None:
    """OCR fallback: render PDF pages as images and send to Gemini Vision.

    Used when pdfplumber returns empty text (scanned/image-only PDFs).
    Renders up to 3 pages at 150 DPI via PyMuPDF, base64-encodes as PNG,
    then calls Gemini Vision with the same extraction prompt.
    Returns parsed dict or None on failure.
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        logger.warning("PyMuPDF not installed — OCR fallback unavailable")
        return None

    try:
        doc = fitz.open(pdf_path)
        b64_images = []
        for page_num in range(min(3, len(doc))):
            page = doc[page_num]
            # 150 DPI is enough for Gemini Vision to read invoice text cleanly
            mat = fitz.Matrix(150 / 72, 150 / 72)
            pix = page.get_pixmap(matrix=mat, colorspace=fitz.csRGB)
            img_bytes = pix.tobytes("png")
            b64_images.append(base64.b64encode(img_bytes).decode("utf-8"))
        doc.close()
    except Exception as exc:
        logger.warning("PDF-to-image rendering failed: %s", exc)
        return None

    if not b64_images:
        return None

    llcs = "\n".join(f"- {llc}" for llc in config.get("llcs", []))
    system = render("ap_invoice_extract_system")
    # invoice_text=None: the pages go as images; the prompt says so.
    user = render("ap_invoice_extract", llcs=llcs, invoice_text=None)
    logger.info("OCR fallback: sending %d page image(s) to Gemini Vision", len(b64_images))
    return call_gemini_with_images(system, user, b64_images)

def normalise_amount(raw) -> float | None:
    """Money string/number -> float, or None when it cannot be read.

    Delegates to core.money.parse_amount, which understands ``(1,234.56)``
    (negative), ``USD 500``, ``1.234,56`` and a trailing ``CR`` — the old
    comma-stripping version turned the first two into NULL.
    """
    amount = parse_amount(raw)
    return None if amount is None else float(amount)

def normalise_date(raw) -> str | None:
    """Accept various date formats, return YYYY-MM-DD or None.

    Impossible dates and years outside the plausible window are None (needs
    review), never stored verbatim.
    """
    d = parse_date(raw)
    return d.isoformat() if d else None

# ── Resolve billed_to_llc using config aliases ────────────────────────────────

def resolve_llc(billed_to: str | None, billed_to_llc: str | None, config: dict) -> str | None:
    """Match billed_to or billed_to_llc against known LLCs and aliases."""
    if billed_to_llc and billed_to_llc in config.get("llcs", []):
        return billed_to_llc

    aliases = config.get("llc_aliases", {})
    for candidate in [billed_to_llc, billed_to]:
        if not candidate:
            continue
        for alias, full_name in aliases.items():
            if alias.lower() in candidate.lower():
                return full_name

    return billed_to_llc  # return as-is if we can't resolve it

# ── Main ──────────────────────────────────────────────────────────────────────

def _row_get(row, name):
    """A column of ``row``, or None. Rows arrive as RealDict rows in production
    and as assorted fakes in tests; a row without the column reads as None."""
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return None


def _merge_note(existing, new):
    """``intake_note`` after this parse: step 1's annotations are kept, any
    earlier "Needs review:" segment is replaced by this parse's verdict (a
    re-parse that now reads the amount must not leave the stale warning)."""
    parts = [p for p in str(existing or "").split(" | ")
             if p and not p.startswith("Needs review:")]
    if new:
        parts.append(new)
    return " | ".join(parts) or None


def _post_parse_status(row, now=None) -> tuple[str, str | None, str | None]:
    """(status, paid_at, note) a parsed row lands in.

    A row step1 flagged `historical` (older than `--historical-paid-days` at
    intake) was settled by hand long before it reached ap_db; it is parsed so
    the record is complete, then marked `paid` — never queued for approval.
    """
    _col = lambda name: _row_get(row, name)  # noqa: E731 - a row without the column is not historical
    hist = bool(_col("historical"))
    if not hist:
        return "pending_approval", None, None
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    received = _col("email_received_at")
    note = (f"Historical invoice (email received {str(received or '?')[:10]}) — "
            f"marked paid at backfill intake, not queued for approval")
    return "paid", stamp, note


def parse_invoices(config: dict, invoice_id: int = None, retry_errors: bool = False, dry_run: bool = False, store=None) -> int:
    """Run step 2. Returns number of invoices successfully parsed.

    Folder routing intentionally happens in step 4. Step 2 only extracts fields
    from the PDF and advances status fetched → pending_approval.
    """

    store = get_or_default_store(store)
    init_db(config)
    conn, dest_db, tmp_db = open_db(config)

    # Build query
    if invoice_id:
        rows = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchall()
    elif retry_errors:
        rows = conn.execute(
            f"SELECT * FROM invoices WHERE status IN {sql_in(PARSEABLE_STATUSES)}").fetchall()
    else:
        rows = conn.execute("SELECT * FROM invoices WHERE status = 'fetched'").fetchall()

    logger.info("Found %d invoice(s) to parse", len(rows))
    parsed_count = 0

    for row in rows:
        inv_id = row["id"]
        pdf_path = row["inbox_path"]
        tmp_path = None

        # One bad row must not abort the whole step. Before this, a missing PDF
        # (FileNotFoundError) left parse_invoices BEFORE save_db ran, so every
        # update made earlier in the same run was rolled back with it —
        # production run #1895, 2026-10-13, retried identically as #1896. The
        # message carries "not found", which is what Retry's ap.py:214-219
        # branch keys on to treat the row as a missing PDF.
        #
        # Each row runs inside a SAVEPOINT. The whole step is ONE Postgres
        # transaction (one save_db commit at the end, which is also why a
        # killed /api/ap/parse child leaves its row untouched). Without the
        # savepoint a SERVER-side error in one row's UPDATE — a statement
        # timeout, a deadlock — aborts that transaction: the except-branch's
        # own error UPDATE then raises InFailedSqlTransaction, escapes the
        # loop, and every earlier good row is rolled back. Rolling back to the
        # savepoint undoes only the failed row and keeps the transaction live.
        if not dry_run:
            conn.execute("SAVEPOINT step2_row")
        try:
            logger.info("Parsing invoice id=%d: %s", inv_id, pdf_path)

            # Extract PDF text via storage provider (handles both local  and GDrive)
            tmp_path = store.download_to_temp(pdf_path)
            text = extract_pdf_text(str(tmp_path))

            # OCR fallback: scanned/image-only PDFs return empty text — try Gemini Vision
            extracted = None
            if not text:
                logger.info("Invoice %d: no extractable text — attempting Gemini Vision OCR", inv_id)
                extracted = call_llm_vision(config, str(tmp_path))
                if extracted:
                    logger.info("Invoice %d: OCR fallback succeeded", inv_id)
                else:
                    cleanup_tempfile(tmp_path)
                    msg = "PDF text extraction returned empty and Gemini Vision OCR also failed — scanned image may be too low quality"
                    logger.warning("Invoice %d: %s", inv_id, msg)
                    if not dry_run:
                        conn.execute(
                            "UPDATE invoices SET status='error', error_message=? WHERE id=?",
                            (msg, inv_id)
                        )
                    continue

            cleanup_tempfile(tmp_path)

            # Call LLM for field extraction (text path only; vision path already has extracted)
            if extracted is None:
                extracted = call_llm(config, text)
            if not extracted:
                msg = "LLM extraction failed (no parseable JSON returned)"
                logger.error("Invoice %d: %s", inv_id, msg)
                if not dry_run:
                    conn.execute(
                        "UPDATE invoices SET status='error', error_message=? WHERE id=?",
                        (msg, inv_id)
                    )
                continue

            # Normalise fields
            #
            # The vendor Gemini read OVERWRITES step 1's sender-derived name only
            # when it is plausibly a company: a street address or PO box (it picks
            # the first line it finds) used to replace a good name, and step 4
            # could then create a vendor folder from it.
            gemini_vendor = validate_vendor_name(extracted.get("vendor_name"))
            kept_vendor = _row_get(row, "vendor_name")
            if gemini_vendor:
                vendor_name = gemini_vendor
            else:
                if extracted.get("vendor_name"):
                    logger.warning("Invoice %d: rejected vendor %r — keeping intake name %r",
                                   inv_id, extracted.get("vendor_name"), kept_vendor)
                vendor_name = str(kept_vendor).strip() or None if kept_vendor else None
            invoice_number = str(extracted.get("invoice_number") or "").strip() or None
            invoice_date = normalise_date(extracted.get("invoice_date"))
            due_date = normalise_date(extracted.get("due_date"))
            amount_due = normalise_amount(extracted.get("amount_due"))
            currency = str(extracted.get("currency") or "USD").strip()
            billed_to = str(extracted.get("billed_to") or "").strip() or None
            billed_to_llc = str(extracted.get("billed_to_llc") or "").strip() or None
            description = str(extracted.get("description") or "").strip() or None

            billed_to_llc = resolve_llc(billed_to, billed_to_llc, config)

            logger.info(
                "Invoice %d: vendor='%s' amount=%s due=%s llc='%s'",
                inv_id, vendor_name, amount_due, due_date, billed_to_llc
            )

            # An all-null extraction is a failed extraction, not a parsed
            # invoice: it used to advance the row to pending_approval with every
            # field empty. status='error' keeps it visible and retryable.
            if not any((gemini_vendor, invoice_number, amount_due, invoice_date, due_date)):
                msg = "Extraction returned no usable fields (vendor, number, amount, dates all empty)"
                logger.warning("Invoice %d: %s", inv_id, msg)
                if not dry_run:
                    conn.execute(
                        "UPDATE invoices SET status='error', error_message=? WHERE id=?",
                        (msg, inv_id),
                    )
                continue

            missing = []
            if amount_due is None:
                missing.append("amount")
            if validate_vendor_name(vendor_name) is None:
                missing.append("vendor")
            intake_note = _merge_note(
                _row_get(row, "intake_note"),
                f"Needs review: could not read the {' or '.join(missing)}" if missing else None)

            # Vendor + invoice-number check. Production held duplicate pairs
            # (Acme Pest #2500417, Sunward, five Fine Finish invoices) the
            # same email delivered twice or forwarded again. A person who has
            # looked at a flagged duplicate and promoted it sets
            # classification='duplicate_ok', which is the override.
            dup = None
            if _row_get(row, "classification") != "duplicate_ok":
                dup = find_duplicate(conn, vendor_name, invoice_number, amount_due,
                                     exclude_id=inv_id, invoice_date=invoice_date)
            if dup:
                # Always 'review', historical (backfill) rows included. They
                # used to become 'deleted', which no screen shows: a wrong
                # duplicate call on a backfilled bill was invisible. A hidden
                # wrong call is worse than a visible one.
                dup_status = "review"
                dup_note = (f"Duplicate of invoice #{dup['id']} ({dup.get('vendor_name')}, "
                            f"#{dup.get('invoice_number')}, status {dup.get('status')})")
                logger.warning("Invoice %d: %s -> %s", inv_id, dup_note, dup_status)
                if not dry_run:
                    conn.execute("""
                        UPDATE invoices SET
                            vendor_name       = ?,
                            invoice_number    = ?,
                            invoice_date      = ?,
                            due_date          = ?,
                            amount_due        = ?,
                            currency          = ?,
                            billed_to_llc     = ?,
                            description       = ?,
                            status            = ?,
                            classification    = 'duplicate',
                            error_message     = ?,
                            parsed_at         = ?
                        WHERE id = ?
                    """, (
                        vendor_name, invoice_number, invoice_date, due_date,
                        amount_due, currency, billed_to_llc, description,
                        dup_status, dup_note,
                        datetime.now(timezone.utc).isoformat(),
                        inv_id,
                    ))
                parsed_count += 1
                continue

            new_status, paid_at, note = _post_parse_status(row)
            if new_status == "paid" and not dry_run:
                # Historical row (backfill): the record is complete, the bill
                # was settled long ago — land it as paid, never in the queue.
                logger.info("Invoice %d: historical — marked paid, not queued", inv_id)
                conn.execute("""
                    UPDATE invoices SET
                        vendor_name       = ?,
                        invoice_number    = ?,
                        invoice_date      = ?,
                        due_date          = ?,
                        amount_due        = ?,
                        currency          = ?,
                        billed_to_llc     = ?,
                        description       = ?,
                        status            = 'paid',
                        paid_at           = COALESCE(paid_at, ?),
                        error_message     = ?,
                        intake_note       = ?,
                        parsed_at         = ?
                    WHERE id = ?
                """, (
                    vendor_name, invoice_number, invoice_date, due_date,
                    amount_due, currency, billed_to_llc, description,
                    paid_at, note, intake_note,
                    datetime.now(timezone.utc).isoformat(),
                    inv_id,
                ))
            elif not dry_run:
                conn.execute("""
                    UPDATE invoices SET
                        vendor_name       = ?,
                        invoice_number    = ?,
                        invoice_date      = ?,
                        due_date          = ?,
                        amount_due        = ?,
                        currency          = ?,
                        billed_to_llc     = ?,
                        description       = ?,
                        status            = 'pending_approval',
                        error_message     = NULL,
                        intake_note       = ?,
                        parsed_at         = ?
                    WHERE id = ?
                """, (
                    vendor_name, invoice_number, invoice_date, due_date,
                    amount_due, currency, billed_to_llc, description,
                    intake_note,
                    datetime.now(timezone.utc).isoformat(),
                    inv_id,
                ))

            parsed_count += 1
        except Exception as exc:
            # Record this row and keep going.
            logger.error("Invoice %d: parse failed: %s", inv_id, exc, exc_info=True)
            try:
                cleanup_tempfile(tmp_path)
            except Exception:  # a cleanup failure must not mask the row's error
                logger.warning("Invoice %d: temp-file cleanup failed", inv_id, exc_info=True)
            if not dry_run:
                conn.execute("ROLLBACK TO SAVEPOINT step2_row")
                conn.execute(
                    "UPDATE invoices SET status='error', error_message=? WHERE id=?",
                    (f"Parse failed: {exc}", inv_id),
                )
            continue
        finally:
            # Every path — success, the in-body `continue`s, the except — ends
            # the row's savepoint. After ROLLBACK TO SAVEPOINT it still exists,
            # so RELEASE is valid there too.
            if not dry_run:
                conn.execute("RELEASE SAVEPOINT step2_row")

    if not dry_run:
        save_db(conn, dest_db, tmp_db)
    else:
        conn.close()

    logger.info("Step 2 complete: %d invoice(s) parsed", parsed_count)
    return parsed_count

# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Step 2 — Parse invoice PDFs with LLM")
    parser.add_argument("--invoice-id", type=int, help="Process a specific invoice by DB id")
    parser.add_argument("--retry-errors", action="store_true", help="Re-attempt failed invoices")
    parser.add_argument("--dry-run", action="store_true", help="Extract but don't write to DB")
    parser.add_argument("--config", default=ap_config_path())
    args = parser.parse_args()

    with open(args.config) as f:
        config = json.load(f)

    n = parse_invoices(
        config,
        invoice_id=args.invoice_id,
        retry_errors=args.retry_errors,
        dry_run=args.dry_run,
    )
    sys.exit(0 if n >= 0 else 1)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
