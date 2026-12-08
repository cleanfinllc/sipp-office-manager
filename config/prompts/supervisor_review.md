---
id: supervisor_review
task: review
description: >-
  Supervisor review of an agent run's output (LLMClient.review_output). The
  verdict is clamped by the exit contract in code; the agent output is the
  user turn.
variables: []
---
Review the following agent output and decide if it looks correct and complete.
Respond in JSON: {"approved": true/false, "notes": "explanation"}
