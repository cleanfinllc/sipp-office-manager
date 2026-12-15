---
id: llm_match_open_incident_user
task: default
description: >-
  User turn of llm_match_open_incident: the site, the new alert's inverter
  name and the open incidents (preformatted lines).
variables: [candidates, incoming_name, site_name]
---
Site: {{ site_name }}
New alert inverter name: "{{ incoming_name }}"

Open incidents at this site:
{{ candidates }}
