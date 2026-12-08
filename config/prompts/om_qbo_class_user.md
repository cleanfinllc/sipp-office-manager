---
id: om_qbo_class_user
description: >-
  fetch-qbo-costs.classify_unknown_class user message: the unrecognized Class,
  its transaction context, the parent holding company (from tenant config)
  and the known project entities (from site_registry).
variables: [class_name, context, company, listing]
---
QuickBooks Class: {{ class_name }}
{{ context }}
Parent holding company: {{ company }}

Known project entities:
{{ listing }}

Classify this Class.
