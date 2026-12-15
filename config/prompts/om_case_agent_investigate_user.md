---
id: om_case_agent_investigate_user
task: om_agent
description: >-
  The INVESTIGATE turn's user message: the rendered case, the tool results so
  far, and the reply shape. The case text is data (its untrusted parts are
  fenced by core/om_case/case_file.py).
variables: [case_text, notes]
---
{{ case_text }}

{{ notes }}

Return {"tools": [...]} or {"tools": []}.
