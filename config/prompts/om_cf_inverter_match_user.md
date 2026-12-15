---
id: om_cf_inverter_match_user
description: >-
  cf_report_lib._llm_match_site_inverters user message: one site's PDF and API
  inverter listings (preformatted "[i] name=... CF=...%" lines).
variables: [site_name, pdf_lines, api_lines]
---
Site: {{ site_name }}

PDF inverters:
{{ pdf_lines }}

API inverters:
{{ api_lines }}

Match each PDF inverter to the best API inverter.
