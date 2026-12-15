---
id: ap_folder_route
description: >-
  AP step 4 (step4_file.py::resolve_folder_with_llm): pick one destination
  folder from the listed invoices folders, with the matching rules. Vendor
  name, PDF text and folder list are data.
variables: [vendor_name, pdf_text, folder_list]
---
Pick the correct destination folder for an invoice.

Vendor name extracted from invoice: {{ vendor_name or "(unknown)" }}

Invoice text excerpt:
{{ pdf_text or "(text could not be extracted)" }}

Valid destination folders (choose exactly one name from this list, or return null):
{{ folder_list }}

Matching rules:
- Match primarily on vendor / company name.
- Folders follow patterns like "OM - [Project] - [Vendor]", "Legal - [Vendor]", or just "[Vendor]".
- If one vendor has multiple project folders, pick the one whose project matches the invoice text.
- Return confidence < 0.5 if you are not sure.

{"folder": "<exact name from the list, or null>", "confidence": <0.0-1.0>, "reason": "<one sentence>"}
