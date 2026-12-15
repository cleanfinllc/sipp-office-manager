---
id: llm_resolve_site_name_user
task: default
description: >-
  User turn of llm_resolve_site_name: the name and the candidate list
  (preformatted '- name' lines).
variables: [candidates, name]
---
Site name to resolve: {{ name }}

Candidates:
{{ candidates }}
