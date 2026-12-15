---
id: orchestrator_plan_user
task: orchestrator_plan
description: >-
  User turn of the orchestrator planner: the router's intent hint, the recent
  conversation (this session's previous turns, server-side), and the request.
  All three are data.
variables: [context, intent, message]
---
Router intent hint: {{ intent }}

Conversation context:
{{ context }}

Request:
{{ message }}
