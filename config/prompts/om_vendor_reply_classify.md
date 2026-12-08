---
id: om_vendor_reply_classify
description: >-
  4-monitor-threads.classify_vendor_reply: label a vendor's reply on a
  dispatch thread (no_response / acknowledged / committed / resolved). The
  reply text (untrusted vendor mail, truncated by the caller) is a variable.
variables: [reply_text]
---
Classify this vendor reply to a solar equipment service dispatch email.
Return a JSON object with one field: "label"
Valid labels:
  "no_response"  - OOO auto-reply, delivery bounce, or automated acknowledgment with no human intent
  "acknowledged" - Human reply but no specific commitment or timeline
  "committed"    - Vendor committed to a specific action, date, or technician dispatch
  "resolved"     - Vendor confirms the repair or issue is complete

Reply text:
---
{{ reply_text }}
---
JSON:
