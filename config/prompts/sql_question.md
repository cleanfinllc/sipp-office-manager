---
id: sql_question
task: sql
description: >-
  The user turn of text-to-SQL (LLMClient.generate_sql); the system
  instruction is sql_system.
variables: [question]
---
Question: "{{ question }}"

Write a DuckDB SQL query to answer this question. Return only the SQL, nothing else.
