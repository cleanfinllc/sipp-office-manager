---
id: log_checker_analyze_user
task: default
description: >-
  User turn of log_checker_analyze: the agent, its exit code and the first 6000
  characters of stdout + stderr.
variables: [agent_key, output, returncode]
---
Agent: {{ agent_key }}  |  Exit code: {{ returncode }}

Output:
{{ output }}
