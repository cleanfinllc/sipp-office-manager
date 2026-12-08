"""
debug_invoice_text.py -- Dump page 0 extracted text from sample PPA invoices.

Shows exactly what pdfplumber sees so we can fix the amount regex.

Usage:
    python scripts\debug_invoice_text.py
    python scripts\debug_invoice_text.py --llc "Example Project Co"
    python scripts\debug_invoice_text.py --max 2
"""

import argparse
import json
import re
import sys
from pathlib import Path

try:
    import pdfplumber
except ImportError:
    print("ERROR: pip install pdfplumber --break-system-packages")
    sys.exit(1)

SCRIPT_DIR  = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
CONFIG_PATH = module_config_path("ar-checker", "ar-config.json")

AMOUNT_PATTERNS = [
    r"Total\s+Amount\s+Due[:\s\$]+([0-9,]+\.[0-9]{2})",
    r"Total\s+Due[:\s\$]+([0-9,]+\.[0-9]{2})",
    r"Invoice\s+Total[:\s\$]+([0-9,]+\.[0-9]{2})",
    r"Amount\s+Due[:\s\$]+([0-9,]+\.[0-9]{2})",
    r"TOTAL[:\s\$]+([0-9,]+\.[0-9]{2})",
    r"\bTotal[:\s]+\$\s*([0-9,]+\.[0-9]{2})",
]

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--llc",  type=str, help="Limit to one LLC")
    parser.add_argument("--max",  type=int, default=1, help="PDFs per LLC to show (default 1)")
    parser.add_argument("--year", type=int, default=None)
    args = parser.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text())
    scan_years = {args.year} if args.year else set(cfg["scan_years"])

    for project_co, llc_cfg in cfg["llcs"].items():
        if args.llc and project_co != args.llc:
            continue

        base = Path(llc_cfg["ppa_billing_base"])
        if not base.exists():
            print(f"[SKIP] {project_co} — folder not found: {base}")
            continue

        shown = 0
        for month_folder in sorted(base.iterdir()):
            if shown >= args.max:
                break
            if not month_folder.is_dir():
                continue

            pdfs = list(month_folder.glob("*.pdf")) + list(month_folder.glob("*.PDF"))
            if not pdfs:
                continue

            pdf_path = pdfs[0]
            print(f"\n{'='*70}")
            print(f"LLC   : {project_co}")
            print(f"File  : {pdf_path.name}")
            print(f"Folder: {month_folder.name}")
            print(f"{'='*70}")

            try:
                with pdfplumber.open(str(pdf_path)) as pdf:
                    if not pdf.pages:
                        print("[ERROR] No pages")
                        continue
                    text = pdf.pages[0].extract_text() or ""
            except Exception as e:
                print(f"[ERROR] {e}")
                continue

            # Print the page 0 text with line numbers
            lines = text.splitlines()
            print(f"\n--- PAGE 0 TEXT ({len(lines)} lines) ---")
            for i, line in enumerate(lines, 1):
                print(f"  {i:3d}: {line}")

            # Show what our patterns match
            print("\n--- PATTERN MATCHES ---")
            any_match = False
            for pat in AMOUNT_PATTERNS:
                m = re.search(pat, text, re.IGNORECASE)
                if m:
                    print(f"  MATCH: {pat[:60]}")
                    print(f"         -> '{m.group(0)[:80]}'  =>  ${m.group(1)}")
                    any_match = True
            if not any_match:
                print("  *** NO PATTERNS MATCHED ***")

            # Also look for lines containing dollar amounts
            print("\n--- LINES WITH DOLLAR AMOUNTS ---")
            for i, line in enumerate(lines, 1):
                if re.search(r'\$?\s*[0-9,]+\.[0-9]{2}', line):
                    print(f"  {i:3d}: {line}")

            shown += 1

if __name__ == "__main__":
    main()
