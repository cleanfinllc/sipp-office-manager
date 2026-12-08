---
id: om_vendor_report_triage_user
description: >-
  6-vendor-reports.classify user message: the inbound message's sender,
  subject and body (untrusted mail, truncated by the caller).
variables: [sender, subject, body]
---
From: {{ sender }}
Subject: {{ subject }}

Message:
{{ body }}
