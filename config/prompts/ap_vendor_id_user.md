---
id: ap_vendor_id_user
description: >-
  AP intake (_common.py::identify_vendor_for_intake): user message carrying
  the email metadata, an optional PDF excerpt and the known-vendor list (all
  data).
variables: [sender, subject, pdf_text, vendor_list]
---
Email From: {{ sender }}
Subject: {{ subject }}{% if pdf_text %}

PDF text excerpt (first 1000 chars):
{{ pdf_text }}{% endif %}{% if vendor_list %}
Known vendors in this system:
{{ vendor_list }}{% endif %}

Identify the vendor company name.
