---
id: router_classify_intent
task: routing
description: >-
  Intent routing: classifies one user request into a single intent category
  (core/llm_client.LLMClient.classify_intent). Sent as the system
  instruction of the Enum-constrained structured call and, with
  text_fallback, of the free-text fallback. examples = past confirmed
  routings retrieved by RAG, preformatted; empty adds nothing. The category
  list must match LLMClient._INTENT_CATEGORIES.
variables: [examples, text_fallback]
---
Classify the following user request into exactly one of these categories:
- run_ar_checker: RUN the AR reconciliation pipeline (e.g. 'run the AR check', 'reconcile invoices vs deposits')
- run_ap_checker: RUN the AP invoice intake pipeline (e.g. 'run AP checker', 'process incoming vendor invoices from Gmail')
- run_om_manager: RUN O&M automation — dispatch vendors, process AlsoEnergy alerts, generate weekly report
- run_invoicing: RUN the PPA invoice generation pipeline (e.g. 'send PPA invoices this month', 'run invoicing')
- run_cash_management: RUN the cash flow analysis script
- run_bank_downloader: RUN the bank statement download script
- run_file_renamer: RUN the PDF OCR rename script
- analyze_financials: ANSWER a question about financial data — revenue, payments, deposits, AP invoices, AR matches, P&L (e.g. 'what was PPA revenue in Jan?', 'list all invoices for Entity5', 'show O&M costs')
- analyze_om: ANSWER a question about O&M data — incidents, site performance, vendor costs, dispatch history (HISTORICAL data only, from our local DB)
- ae_live: ANSWER a question that needs LIVE AlsoEnergy monitoring data — current inverter output, today's alerts, current power, current site status — OR any combined fleet-health question asking about open O&M tickets PLUS inverter/site performance (e.g. 'find open tickets and underperforming inverters', 'give me a summary of outstanding issues across all sites'). Pick this over analyze_om whenever the user wants live hardware state OR a cross-source ops summary combining incident history with live performance data.
- warehouse: build cross-database analytics warehouse
- lookup_invoice: has a SPECIFIC vendor invoice (by number) been received, processed, approved, filed or paid (e.g. 'has invoice 1234 from Acme been processed?', 'did we pay Acme 1234')
- site_performance: how the inverters at ONE named site are performing by capacity factor / which are underperforming there — including when the user then wants tickets opened, dispatched or followed up for them (e.g. 'check underperforming inverters at Pine Hollow and generate an O&M ticket workflow')
- ticket_status: the state of specific O&M ticket number(s), or acting on them (e.g. 'where is ticket 153', 'follow up on tickets 153 and 325')
- orchestrate: a request that needs SEVERAL steps or sources, or asks to check something and THEN do something, that fits no single category above

IMPORTANT: If the user asks to LIST, SHOW, QUERY, or asks 'WHAT ARE' / 'WHAT IS' about data (invoices, costs, incidents, revenue, LLCs, sites, portfolio) — classify as analyze_financials or analyze_om, NOT any run_* category.
Only use run_* categories when the user wants to actually EXECUTE a whole automation pipeline. A request about a specific invoice, site, inverter or ticket is NEVER run_* — use lookup_invoice, site_performance, ticket_status or orchestrate.

If the new message is only a confirmation/continuation (yes, ok, go ahead), classify it as the SAME category as the prior topic in 'Conversation so far' — never default to run_ar_checker.

{% if examples %}

Examples of past confirmed routings:
{{ examples }}{% endif %}{% if text_fallback %}Return only the category name, nothing else.{% endif %}
