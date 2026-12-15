---
id: analyst_synthesize_question
task: summary
description: >-
  User turn of the data analyst's answer synthesis
  (DataAnalyst._synthesize): the question, the SQL that ran and its result
  rows (preformatted), sent through LLMClient.chat under llm_chat.
variables: [data, question, sql]
---
Question: "{{ question }}"

SQL:
{{ sql }}

Results:
{{ data }}

Answer the question based on these results in plain English.
