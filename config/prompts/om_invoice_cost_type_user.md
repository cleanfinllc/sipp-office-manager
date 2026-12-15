---
id: om_invoice_cost_type_user
description: >-
  fetch-new-invoices._classify_llm user message: the vendor, an optional PDF
  text excerpt, and the configured cost types as preformatted "- name" lines.
variables: [vendor_name, excerpt, cost_type_lines]
---
Vendor name: {{ vendor_name }}
{% if excerpt %}Invoice text excerpt:
{{ excerpt }}

{% else %}
{% endif %}Classify this invoice into exactly one of these categories:
{{ cost_type_lines }}

Reply in JSON only:
{"cost_type": "<category name exactly as listed>", "confidence": <integer 0-100>}
