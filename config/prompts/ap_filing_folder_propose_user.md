---
id: ap_filing_folder_propose_user
description: >-
  AP filing audit (step5_audit.py::propose_folder): user message — the vendor,
  descriptions of its bills and the existing folder list (all data).
variables: [vendor, descriptions, folder_list]
---
Vendor: {{ vendor }}

Its bills:
{{ descriptions }}

Existing folders:
{{ folder_list }}

Which folder should every bill from this vendor be filed in?
