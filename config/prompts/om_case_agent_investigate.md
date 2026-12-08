---
id: om_case_agent_investigate
task: om_agent
description: >-
  The case agent's optional INVESTIGATE turn (core/om_agent/graph.py::
  investigate): the base prompt, restricted to asking for read-only tools.
variables: [base]
---
{{ base }}
Ask for read-only tools only.
