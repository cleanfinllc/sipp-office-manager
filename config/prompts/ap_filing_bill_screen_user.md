---
id: ap_filing_bill_screen_user
description: >-
  AP filing audit (step5_audit.py::screen_document): user message — the email
  envelope, the attachment name and the document text (all untrusted data).
variables: [sender, subject, filename, text]
---
Email sender: {{ sender or "(unknown)" }}
Email subject: {{ subject or "(none)" }}
Attachment: {{ filename or "(unknown)" }}

<document>
{{ text or "(no text could be extracted)" }}
</document>

Is this a bill one of our entities owes?
