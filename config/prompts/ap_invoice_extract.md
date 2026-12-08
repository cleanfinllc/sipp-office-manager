---
id: ap_invoice_extract
description: >-
  AP step 2 (modules/ap-checker/scripts/step2_parse.py call_llm /
  call_llm_vision): the invoice field-extraction request. Known Project Cos
  come from ap-config `llcs`; invoice_text is the PDF text excerpt, or none
  when the pages are attached as images.
variables: [llcs, invoice_text]
---
You are a precise invoice data extractor. Extract the following fields from the invoice text below.
Return ONLY a valid JSON object with exactly these keys — no explanation, no markdown, no extra text.

Required JSON structure:
{
  "vendor_name": "The company or person who sent this invoice (string)",
  "invoice_number": "Invoice/reference/order number (string or null)",
  "invoice_date": "Date the invoice was issued, format YYYY-MM-DD (string or null)",
  "due_date": "Payment due date, format YYYY-MM-DD (string or null)",
  "amount_due": "Total amount due as a number, no currency symbol (float or null)",
  "currency": "Currency code, e.g. USD (string, default USD)",
  "billed_to": "Name of the company or person being billed (string or null)",
  "billed_to_llc": "If the billed-to entity is one of the known LLCs, return the full Project Co; else null",
  "description": "One-sentence summary of what this invoice is for (string)"
}

Known Project Cos (use these exactly if matched):
{{ llcs }}

Invoice text:
---
{% if invoice_text is none %}[See attached invoice images]{% else %}{{ invoice_text }}{% endif %}
---

