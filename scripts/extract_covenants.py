#!/usr/bin/env python3
"""Extract coverage-ratio covenants from lease and loan documents.

Seven of eight SPVs have no DSCR covenant configured, so the monitor reports
them UNASSESSED — it can state the arithmetic but not compliance. The thresholds
exist only in the executed lease and loan documents. This reads those documents
and PROPOSES covenant records for a human to approve.

"DSCR" is the generic name here for any coverage ratio a financing can impose:
debt service coverage, fixed-charge coverage, rent coverage, debt yield. They
are the same shape — a ratio, an operator, a threshold, a test frequency — so
they normalise to one record.

WHY THIS PROPOSES RATHER THAN WRITES
------------------------------------
A covenant threshold decides whether an entity is reported in breach to a
lender. An extracted number that is silently wrong produces exactly the false
comfort this whole area has been suffering from: `min=0.00` passing every DSCR,
a reserve "fully funded" against a balance nobody read, an AP invoice classified
by a prompt naming the wrong companies. So every finding carries the VERBATIM
QUOTE and PAGE NUMBER that produced it, and nothing reaches config or the
covenants table until a person has read that quote.

Extraction hands the PDF to Gemini whole and uses its native document
understanding — OCR, layout, tables and page structure in one pass, so a scanned
execution and a born-digital one take the same path. Gemini runs at temperature 0
on the JSON path, so the same document yields the same answer.

Usage:
    python3 scripts/extract_covenants.py --path docs/loan.pdf --entity "EX 1 Solar LLC"
    python3 scripts/extract_covenants.py --path ~/leases/            # a directory
    python3 scripts/extract_covenants.py --drive "Project Construction and Operations/X/Financing"
    python3 scripts/extract_covenants.py --path loan.pdf --json-out proposals.json

Review the output, then copy accepted covenants into config/local/debt.json
(instruments[].covenants) or leases.json and run scripts/sync_finance_terms.py.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.prompts import render  # noqa: E402

# The extraction instructions are tracked config
# (config/prompts/covenant_extract_system.md), reviewed like code.
SYSTEM_PROMPT = render("covenant_extract_system")


def pick_directory(start: str | None = None) -> str | None:
    """Open a native folder picker and return the chosen path as a WSL path.

    Uses the Windows FolderBrowserDialog through WSL interop, because that is
    what can actually see the drives the documents live on: Google Drive for
    Desktop mounts at /mnt/n, the company share at /mnt/y, and a Linux-side
    dialog would show neither usefully. No GTK/Qt dialog tool is installed here
    and tkinter is absent, so this is the only native option available.

    Returns None if the user cancels or interop is unavailable — the caller
    should fall back to --path rather than guessing a directory.
    """
    import shutil
    import subprocess

    if not shutil.which("powershell.exe"):
        print("No folder picker available (powershell.exe not found). Use --path.",
              file=sys.stderr)
        return None

    init = ""
    if start:
        try:
            win = subprocess.run(["wslpath", "-w", start], capture_output=True,
                                 text=True, timeout=10).stdout.strip()
            if win:
                init = f"$f.SelectedPath = '{win}';"
        except Exception:
            pass

    # A TopMost owner window is required: launched from WSL the dialog has no
    # parent, and Windows opens it BEHIND the active application where it looks
    # like nothing happened and returns "cancelled" the moment it is dismissed.
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms | Out-Null; "
        "$owner = New-Object System.Windows.Forms.Form; "
        "$owner.TopMost = $true; $owner.ShowInTaskbar = $false; "
        "$owner.StartPosition = 'CenterScreen'; $owner.Size = '1,1'; "
        "$owner.Show(); $owner.Activate(); "
        "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$f.Description = 'Select the folder containing lease / loan documents'; "
        "$f.ShowNewFolderButton = $false; "
        f"{init}"
        "$r = $f.ShowDialog($owner); "
        "$owner.Close(); "
        "if ($r -eq [System.Windows.Forms.DialogResult]::OK) "
        "{ Write-Output $f.SelectedPath }"
    )
    print("  Opening folder picker on your desktop...", file=sys.stderr)
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-Command", ps],
                             capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        print("  Picker timed out.", file=sys.stderr)
        return None

    win_path = (out.stdout or "").strip().splitlines()
    win_path = win_path[-1].strip() if win_path else ""
    if not win_path:
        print("  No folder selected.", file=sys.stderr)
        return None

    try:
        wsl = subprocess.run(["wslpath", "-u", win_path], capture_output=True,
                             text=True, timeout=10).stdout.strip()
    except Exception:
        wsl = ""
    chosen = wsl or win_path
    print(f"  Selected: {chosen}", file=sys.stderr)
    return chosen


CHUNK_PAGES = 25   # pages per call for large documents


def _pdf_page_count(pdf_path: Path) -> int:
    try:
        import fitz
        with fitz.open(str(pdf_path)) as d:
            return d.page_count
    except Exception:
        return 0


def _iter_chunks(pdf_path: Path, pages_per_chunk: int):
    """Yield (first_page, last_page, pdf_bytes) — the whole file if it is small.

    If PyMuPDF cannot parse the file (damaged, unusual producer, not really a
    PDF), send it whole and let Gemini try. Refusing to read a document because
    a local library dislikes it would be a worse outcome than a partial answer.
    """
    try:
        import fitz
        doc = fitz.open(str(pdf_path))
    except Exception:
        yield 1, 0, pdf_path.read_bytes()
        return
    try:
        n = doc.page_count
        if n <= pages_per_chunk:
            yield 1, n, pdf_path.read_bytes()
            return
        for start in range(0, n, pages_per_chunk):
            end = min(start + pages_per_chunk, n)
            chunk = fitz.open()
            chunk.insert_pdf(doc, from_page=start, to_page=end - 1)
            data = bytes(chunk.tobytes())
            chunk.close()
            yield start + 1, end, data
    finally:
        doc.close()


def extract_from_pdf(pdf_path: Path, max_pages: int = 0) -> dict[str, Any]:
    """Extract covenants from one document via Gemini's native PDF understanding.

    The PDF goes to Gemini as-is when it is short, and in PAGE CHUNKS when it is
    not. Chunking is not an optimisation — it is correctness. A 76-page scanned
    Pine Hollow lease sent whole came back "no covenant found", and a probe showed
    the model had read only 37 of the 76 pages while reporting that a financial
    covenant section existed. Re-read in 25-page chunks, every page was seen and
    the negative became trustworthy. A silent partial read is the worst possible
    failure here: it looks exactly like "this document imposes no covenant".

    Gemini does its own OCR and keeps layout, tables and page structure, so a
    scanned execution and a born-digital one take the same path. Page numbers
    reported by the model are offset back to the real document.
    """
    from core.gemini_helper import call_gemini_with_documents

    n_pages = _pdf_page_count(pdf_path)
    result: dict[str, Any] = {
        "file": str(pdf_path),
        "size_bytes": pdf_path.stat().st_size,
        "pages": n_pages,
        "chunks": 0,
        "pages_read": 0,
        "method": "gemini-native-pdf",
        "covenants": [],
        "document_type": None,
        "borrower_or_lessee": None,
        "error": None,
    }

    errors = []
    for first, last, data in _iter_chunks(pdf_path, CHUNK_PAGES):
        result["chunks"] += 1
        user = render("covenant_extract_chunk", filename=pdf_path.name,
                      first=first, last=last, total_pages=n_pages)
        parsed = call_gemini_with_documents(SYSTEM_PROMPT, user,
                                            [(data, "application/pdf")],
                                            task="covenants")
        if not parsed:
            errors.append(f"pages {first}-{last}: no response")
            continue
        result["pages_read"] += (last - first + 1)
        result["document_type"] = result["document_type"] or parsed.get("document_type")
        result["borrower_or_lessee"] = (result["borrower_or_lessee"]
                                        or parsed.get("borrower_or_lessee"))
        for c in parsed.get("covenants") or []:
            # Model page numbers are relative to the chunk it was given.
            if first > 1 and isinstance(c.get("page"), int):
                c["page_in_chunk"] = c["page"]
                c["page"] = first + c["page"] - 1
            result["covenants"].append(c)

    # De-duplicate: the same covenant can straddle a chunk boundary.
    seen, unique = set(), []
    for c in result["covenants"]:
        key = (c.get("covenant_type"), c.get("threshold"), c.get("operator"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(c)
    result["covenants"] = unique

    if errors:
        result["error"] = "; ".join(errors)
    # A partial read must never masquerade as "no covenant here".
    if n_pages and result["pages_read"] < n_pages and not result["covenants"]:
        result["error"] = ((result["error"] + "; ") if result["error"] else "") + \
            f"only {result['pages_read']}/{n_pages} pages read — 'none found' is NOT reliable"
    return result


def _print_report(results: list[dict], entity: str | None) -> int:
    found = 0
    print()
    print("=" * 78)
    print("  COVERAGE RATIO COVENANTS — PROPOSED, NOT APPLIED")
    print("=" * 78)
    for r in results:
        print(f"\n  {Path(r['file']).name}")
        print(f"    {r['size_bytes']:,} bytes  {r.get('pages','?')} pages  "
              f"read {r.get('pages_read','?')} in {r.get('chunks','?')} chunk(s)")
        if r.get("document_type"):
            print(f"    type={r['document_type']}  party={r.get('borrower_or_lessee')}")
        if r["error"]:
            print(f"    ERROR: {r['error']}")
        if not r["covenants"]:
            print("    no coverage ratio covenant found in this document")
            continue
        for c in r["covenants"]:
            found += 1
            print(f"\n    [{c.get('covenant_type','?')}] "
                  f"{c.get('operator','?')} {c.get('threshold','?')}  "
                  f"tested {c.get('measurement_freq','?')}  "
                  f"confidence={c.get('confidence','?')}")
            if c.get("definition"):
                print(f"      definition : {str(c['definition'])[:150]}")
            if c.get("cure_rights"):
                print(f"      cure       : {str(c['cure_rights'])[:120]}")
            print(f"      page {c.get('page','?')} — VERIFY THIS QUOTE:")
            print(f"      \"{str(c.get('quote',''))[:300]}\"")
    print()
    print("-" * 78)
    print(f"  {found} covenant(s) proposed across {len(results)} document(s).")
    print("  Nothing was written. Read each quote, then add accepted covenants to")
    print("  config/local/debt.json (instruments[].covenants) or leases.json and run")
    print("  scripts/sync_finance_terms.py to load them into the covenants table.")
    if entity:
        print(f"  Target entity: {entity}")
    print("-" * 78)
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--path", help="PDF file, or a directory of PDFs")
    src.add_argument("--drive", help="Drive folder path (provider-relative)")
    src.add_argument("--pick", action="store_true",
                     help="Open a native folder picker to choose the directory")
    ap.add_argument("--entity", help="Entity these documents belong to (label only)")
    ap.add_argument("--json-out", help="Write the raw proposals to this file")
    args = ap.parse_args()

    pdfs: list[Path] = []
    tmpdir = None
    if args.pick:
        chosen = pick_directory(start="/mnt/n")
        if not chosen:
            return 1
        args.path = chosen
    if args.path:
        p = Path(args.path).expanduser()
        if p.is_dir():
            pdfs = sorted(p.rglob("*.pdf"))
        elif p.is_file():
            pdfs = [p]
        else:
            print(f"ERROR: not found: {p}", file=sys.stderr)
            return 1
    else:
        import tempfile
        from core.providers.storage.factory import get_storage_provider
        from core.config_loader import config_path
        with open(config_path("storage.json")) as f:
            store = get_storage_provider(json.load(f))
        tmpdir = Path(tempfile.mkdtemp(prefix="covenants-"))
        names = [n for n in store.listdir(args.drive) if n.lower().endswith(".pdf")]
        if not names:
            print(f"ERROR: no PDFs under Drive path: {args.drive}", file=sys.stderr)
            return 1
        for n in names:
            local = tmpdir / n
            local.write_bytes(store.read_bytes(f"{args.drive}/{n}"))
            pdfs.append(local)

    if not pdfs:
        print("ERROR: no PDFs to read", file=sys.stderr)
        return 1

    print(f"Reading {len(pdfs)} document(s)...")
    results = []
    for pdf in pdfs:
        print(f"  · {pdf.name}")
        try:
            results.append(extract_from_pdf(pdf))
        except Exception as exc:
            results.append({"file": str(pdf), "size_bytes": 0, "method": None,
                            "covenants": [], "document_type": None,
                            "borrower_or_lessee": None,
                            "error": f"{type(exc).__name__}: {exc}"})

    _print_report(results, args.entity)

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(
            {"entity": args.entity, "documents": results}, indent=2))
        print(f"  raw proposals -> {args.json_out}")
    if tmpdir:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
