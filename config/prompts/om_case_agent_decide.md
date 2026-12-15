---
id: om_case_agent_decide
task: om_agent
description: >-
  The case agent's DECIDE system prompt — the base om_case_agent prompt
  followed by the read-only tool list. core/om_agent/graph.py::_system renders
  it; agent_runs.prompt_hash hashes this rendering, i.e. what is sent.
variables: [base, tool_schema]
---
{{ base }}
Available read-only tools (ask for at most a few): {{ tool_schema }}
