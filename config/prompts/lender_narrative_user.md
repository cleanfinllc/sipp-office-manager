---
id: lender_narrative_user
description: >-
  User message for the lender compliance narrative. The status wording is part
  of the prompt: "NOT YET RECORDED" (no DSCR data is not a covenant failure)
  and "UNAVAILABLE" (a section that failed to build is not "none configured")
  keep a bank from reading missing data as a breach. Numbers arrive
  preformatted; guarantee_summary comes from
  core.finance.performance_report.guarantee_status_summary.
variables: [scope, period, site_count, dscr_count, dscr_breakdown, dscr_pass,
  performance_unavailable, has_baseline, expected_kwh, actual_kwh, variance_pct,
  guarantees_unavailable, guarantees_error, guarantee_summary, pnl_rows,
  reserve_count, storage_count]
---
Generate a brief executive narrative for a {{ scope }}-scope lender compliance report for period {{ period }}.

Portfolio stats:
- Sites: {{ site_count }}
- DSCR results: {% if dscr_count %}{{ dscr_count }} monthly results recorded; binding covenant status per entity: {{ dscr_breakdown or 'none' }} ({{ dscr_pass }} passing){% else %}NOT YET RECORDED — debt instruments/DSCR runs pending data onboarding; do NOT describe this as covenant failure{% endif %}
- System performance (trailing 12 months): {% if performance_unavailable %}UNAVAILABLE — section failed; say so{% elif has_baseline %}expected {{ expected_kwh }} kWh vs actual {{ actual_kwh }} kWh ({{ variance_pct }}% variance){% else %}no baseline available{% endif %}
- PPA production guarantees: {% if guarantees_unavailable %}UNAVAILABLE — section failed ({{ guarantees_error }}); say so, do not say none are configured{% else %}{{ guarantee_summary }}{% endif %}
- Monthly P&L entries: {{ pnl_rows }}
- Reserve accounts tracked: {{ reserve_count }}
- Storage assets reporting: {{ storage_count }}

Provide 3-4 paragraphs covering: portfolio health, system performance vs expectations, production-guarantee compliance, DSCR status, and risk factors.
