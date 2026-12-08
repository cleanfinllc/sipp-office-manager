---
id: exit_review
task: default
description: >-
  Advisory LLM colour for a run whose exit code the agent's exit contract does
  not classify (core/exit_contract.review_colour). Output tails are passed
  preformatted ("(empty)" when there is none); the contract stays the source of
  truth for every code it names.
variables: [agent_key, codes, returncode, stderr_tail, stdout_tail]
---
You are reviewing an agent run's exit. Agent: {{ agent_key }}. Return code: {{ returncode }}. Contract codes: {{ codes }}. Stdout tail: {{ stdout_tail }}. Stderr tail: {{ stderr_tail }}. Reply with exactly one word: green, yellow, or red.
