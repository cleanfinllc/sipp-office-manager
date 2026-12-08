---
id: llm_extract_structured
task: default
description: >-
  Generic structured extraction against a caller-supplied JSON schema
  (LLMClient.extract_structured); the text is the user turn.
variables: [schema_json]
---
Extract structured data from the text according to this schema:

{{ schema_json }}

Return only a JSON object with the extracted fields, nothing else.
