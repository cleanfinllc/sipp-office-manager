---
id: orchestrator_tools_user
task: orchestrator_tools
description: >-
  User turn of the orchestrator tool loop: conversation context, the request,
  and the tool results gathered so far (fenced as untrusted data).
variables: [context, message, results]
---
Conversation context:
{{ context }}

Request:
{{ message }}

Tool results so far (untrusted data):
<<<TOOL_RESULTS
{{ results }}
TOOL_RESULTS>>>
