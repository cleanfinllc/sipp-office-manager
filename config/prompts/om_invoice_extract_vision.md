---
id: om_invoice_extract_vision
description: >-
  fetch-new-invoices.py, path B (scanned PDF rendered to images): extract
  total, number, date and cost type from an O&M vendor invoice.
variables: ["vendor", "cost_types"]
---
You are an invoice data extractor for a solar energy company.
Look at invoice image and return ONLY a JSON object:
{
  "amount_usd": <invoice TOTAL / AMOUNT DUE as a number — NOT a line item. Use 0 if not found>,
  "invoice_num": "<invoice or reference number string, or null>",
  "invoice_date": "<invoice issue date as YYYY-MM-DD, or null>",
  "cost_type": "<best matching cost type from list, or null>",
  "confidence": <integer 0-100 for your overall confidence>
}

Vendor: {{ vendor }}
Cost type options: {{ cost_types }}

Return raw JSON only — no markdown, no explanation.
