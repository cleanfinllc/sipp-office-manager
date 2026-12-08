---
id: ap_vendor_folder_match_user
description: >-
  AP filing (_common.py::match_vendor_folder): user message — the candidate
  vendor, optional invoice context and the complete folder list (all data).
variables: [vendor, subject, pdf_text, folder_list]
---
Candidate vendor: {{ vendor or "(unknown)" }}{% if subject %}
Invoice subject/filename: {{ subject }}{% endif %}{% if pdf_text %}
Invoice text excerpt:
{{ pdf_text }}{% endif %}

Existing folders:
{{ folder_list }}

Which folder is this vendor?
