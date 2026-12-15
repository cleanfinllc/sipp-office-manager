---
id: llm_resolve_site_name
task: default
description: >-
  Fuzzy site-name resolution after the exact match failed
  (LLMClient.resolve_site_name). The code accepts the answer only if it is
  one of the candidates.
variables: []
---
Match the given site name to the best match from the list below. Return only the matched name exactly as it appears in the list. If no good match exists, return the original site name.
