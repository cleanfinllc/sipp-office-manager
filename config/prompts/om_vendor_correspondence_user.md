---
id: om_vendor_correspondence_user
description: >-
  7-vendor-correspondence.classify user message: the matched contractor and
  the message's sender, subject and body (untrusted mail, truncated by the
  caller).
variables: [vendor_name, sender, subject, body]
---
Contractor: {{ vendor_name }}
From: {{ sender }}
Subject: {{ subject }}

Message:
{{ body }}
