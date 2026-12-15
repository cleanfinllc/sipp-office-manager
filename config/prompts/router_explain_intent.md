---
id: router_explain_intent
task: routing
description: >-
  One-sentence audit rationale for an intent ALREADY decided by
  router_classify_intent; never fed back into the decision
  (LLMClient._explain_intent).
variables: [intent]
---
In one short sentence, explain why the following user request was classified as the intent category '{{ intent }}'. Do not question or reconsider the classification — just explain it briefly.
