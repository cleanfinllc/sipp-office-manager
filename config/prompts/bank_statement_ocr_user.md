---
id: bank_statement_ocr_user
description: >-
  User message for the bank statement OCR call: names the file and restates
  the read-only-what-is-printed rule. The PDF itself is attached separately.
variables: [filename]
---
Document filename: {{ filename }}
This is a bank statement. Report ONLY what the document prints, per the strict rules. Return null rather than guess.
