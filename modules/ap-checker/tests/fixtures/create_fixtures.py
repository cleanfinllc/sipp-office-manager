"""
Generate synthetic PDF test fixtures for the AP Checker classifier tests.

Run once to (re)create all PDFs in this directory:
    python modules/ap-checker/tests/fixtures/create_fixtures.py

Requires PyMuPDF (fitz), which is already a project dependency.
Text content is deliberately synthetic — no real vendor or customer data.
"""

import io
import json
from pathlib import Path

import fitz  # PyMuPDF

FIXTURES_DIR = Path(__file__).parent

FIXTURES: list[dict] = [
    # ── True AP invoices ──────────────────────────────────────────────────────
    {
        "filename": "invoice_standard.pdf",
        "expected": "invoice",
        "text": (
            "INVOICE\n"
            "Invoice #: INV-2026-0042\n"
            "Bill To: Acme Solar LLC\n"
            "123 Main Street, San Jose CA 95101\n\n"
            "Description                          Amount\n"
            "O&M Services – March 2026            $3,450.00\n"
            "Preventive Maintenance               $1,200.00\n\n"
            "Subtotal: $4,650.00\n"
            "Tax (0%): $0.00\n"
            "Amount Due: $4,650.00\n\n"
            "Payment Terms: Net 30\n"
            "Please remit payment to: Vendor Corp, PO Box 500\n"
        ),
    },
    {
        "filename": "invoice_service_vendor.pdf",
        "expected": "invoice",
        "text": (
            "Vendor Services Inc.\n"
            "789 Industrial Blvd, Fresno CA 93706\n\n"
            "Invoice No.: VSI-4411\n"
            "Invoice Date: 2026-04-15\n"
            "Due Date: 2026-05-15\n\n"
            "Billed To: Ridge Solar Partners LLC\n\n"
            "Services Rendered:\n"
            "  Inverter inspection (4 units)      $800.00\n"
            "  Labor – 8 hrs @ $75/hr             $600.00\n"
            "  Travel                             $125.00\n\n"
            "Grand Total: $1,525.00\n\n"
            "Remit to: Vendor Services Inc., Account 123456789\n"
            "Net 15 — late fee of 1.5% per month after due date\n"
        ),
    },
    {
        "filename": "invoice_utility_style.pdf",
        "expected": "invoice",
        "text": (
            "INVOICE — ACCOUNT STATEMENT\n"
            "Invoice #: UTIL-2026-0331\n"
            "Account: 00-442-8871\n"
            "Statement Date: 2026-03-31\n\n"
            "Previous Balance: $0.00\n"
            "Current Charges: $2,100.00\n"
            "Amount Due: $2,100.00\n\n"
            "Payment Due Date: 2026-04-25\n\n"
            "Please include your account number with payment.\n"
            "Payment Terms: Net 30\n"
        ),
    },
    {
        "filename": "invoice_with_po.pdf",
        "expected": "invoice",
        "text": (
            "TAX INVOICE\n"
            "PO #: 2026-PO-088\n"
            "Invoice Date: 2026-02-28\n"
            "Payment Terms: Net 30\n\n"
            "Bill To:\n"
            "Entity5 Water District Solar LLC\n"
            "PO Box 1000, Madera CA 93638\n\n"
            "Line Items:\n"
            "  Preventive maintenance visit       $950.00\n"
            "  Parts replaced                     $340.00\n\n"
            "Total Due: $1,290.00\n\n"
            "Please remit payment within 30 days.\n"
        ),
    },
    # ── Non-invoice documents (should route to _Review) ───────────────────────
    {
        "filename": "report_inspection.pdf",
        "expected": "review",
        "text": (
            "SITE INSPECTION REPORT\n"
            "Site: Entity1 Solar Array — Site 3\n"
            "Inspection Date: March 14, 2026\n"
            "Inspector: J. Martinez\n\n"
            "Summary of Findings:\n"
            "All panels in good condition. No visible soiling or physical damage.\n"
            "Combiner boxes checked — all breakers nominal.\n"
            "Inverter firmware is current.\n\n"
            "Recommendations:\n"
            "Panel cleaning recommended before summer season.\n"
            "Next inspection scheduled: September 2026.\n\n"
            "This report is for informational purposes only.\n"
        ),
    },
    {
        "filename": "report_panel_wash.pdf",
        "expected": "review",
        "text": (
            "PANEL WASHING COMPLETION REPORT\n"
            "Project: Entity3 Ave Solar — East Array\n"
            "Service Date: April 2, 2026\n"
            "Crew: SunClean Inc. — 3 technicians\n\n"
            "Scope of Work:\n"
            "  - 240 panels cleaned using deionized water\n"
            "  - Pre-wash soiling index: 0.82 (moderate)\n"
            "  - Post-wash soiling index: 0.98 (clean)\n\n"
            "Work completed per service agreement dated 2026-01-01.\n"
            "No additional findings to report.\n"
            "Technician sign-off: completed.\n"
        ),
    },
    {
        "filename": "notice_payment_received.pdf",
        "expected": "review",
        "text": (
            "PAYMENT NOTICE\n"
            "Date: March 31, 2026\n\n"
            "Dear Vendor,\n\n"
            "This is to confirm that payment has been sent for the following:\n"
            "  Invoice #INV-2026-0038     Amount Paid: $3,200.00\n"
            "  Payment method: ACH Transfer\n"
            "  Reference: PAY-2026-0387\n\n"
            "This is not an invoice. Please do not remit payment.\n"
            "Questions? Contact ap@solarco.example.com\n"
        ),
    },
    {
        "filename": "report_field_visit.pdf",
        "expected": "review",
        "text": (
            "FIELD VISIT REPORT\n"
            "Technician: Carlos Rivera\n"
            "Site: Entity2 Solar Site 2\n"
            "Visit Date: 2026-04-10\n\n"
            "Work Performed:\n"
            "  Responding to inverter communication alarm (AE Alert #44821)\n"
            "  Replaced failed communication module in Inverter B-07\n"
            "  Tested all combiner fuses — no issues found\n\n"
            "System Status Post-Visit: NORMAL\n"
            "Follow-up Required: No\n\n"
            "This report documents services rendered under existing service agreement.\n"
            "A separate invoice will be submitted for parts cost.\n"
        ),
    },
]


def _make_pdf(text: str) -> bytes:
    """Create a minimal single-page PDF with the given text using PyMuPDF."""
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    # Insert text starting near the top-left of the page
    page.insert_text(
        (50, 720),
        text,
        fontsize=10,
        fontname="helv",
    )
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


def main():
    created = []
    for spec in FIXTURES:
        path = FIXTURES_DIR / spec["filename"]
        pdf_bytes = _make_pdf(spec["text"])
        path.write_bytes(pdf_bytes)
        created.append(spec["filename"])
        print(f"  Created: {spec['filename']} ({len(pdf_bytes)} bytes)")

    # Write expected_classifications.json
    classifications = {s["filename"]: s["expected"] for s in FIXTURES}
    json_path = FIXTURES_DIR / "expected_classifications.json"
    json_path.write_text(
        json.dumps(classifications, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    print(f"  Created: expected_classifications.json ({len(classifications)} entries)")
    print(f"\nDone — {len(created)} PDF(s) + 1 JSON file written to {FIXTURES_DIR}")


if __name__ == "__main__":
    main()
