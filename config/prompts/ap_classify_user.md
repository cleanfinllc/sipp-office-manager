---
id: ap_classify_user
description: >-
  AP step 1 (step1_fetch.py::llm_classify_with_rag): the per-document user
  message — email metadata, known AP vendors/domains (RAG context) and the
  document text are data; the instructions restate that the biller on the
  document decides AR vs AP.
variables: [sender, subject, vendor_list, domain_list, document_text, parent, domain]
---
Email metadata:
  From:    {{ sender }}
  Subject: {{ subject }}

Known AP vendors already in this system (emails from these are almost always invoices):
{{ vendor_list or "  (none on record yet)" }}

Known sender domains from past AP emails: {{ domain_list or "(none on record yet)" }}

Document text (first 2500 chars):
{{ document_text }}

Instructions:
- Decide AR vs AP from the BILLER PRINTED ON THE DOCUMENT, not from the email sender.
- If the BILLER is {{ parent or "our parent company" }} or one of our portfolio LLCs listed above, it is OUTGOING
  (AR) — classify as "ar_invoice", NOT "invoice" — even when the
  bill-to party is an outside customer.
- An email FROM a {{ domain or "our own" }} address does NOT by itself make the attachment ours: staff
  forward external vendor bills into this mailbox from their own address. If the
  document's letterhead/biller is an outside vendor requesting payment, classify it
  as "invoice" regardless of who emailed it.
- If the sender domain matches a known AP domain, lean toward "invoice" unless the
  document content clearly contradicts it (e.g., says "Payment Received").
- Vendor reports, field-visit summaries, work-order confirmations → "other".
- Remittance advice, payment notices, payment confirmations: decide who is PAID.
  Paid to {{ parent or "our parent company" }} or one of our LLCs → "ar_remittance";
  paid to an outside company, or unclear → "payment_notice".
Classify this document.
