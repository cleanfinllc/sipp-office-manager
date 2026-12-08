---
id: router_enum_instruction
task: routing
description: >-
  LiteLLM-only suffix appended to router_classify_intent: the JSON shape the
  json_object mode must return (LLMClient._call_structured). Gemini uses a
  native Enum schema instead and never sends this.
variables: [intent_list]
---


You MUST respond with a JSON object containing exactly one key "intent" whose value is one of: [{{ intent_list }}]. Example: {"intent": "analyze_financials"}
