---
id: terms_extract_chunk
description: >-
  Asset Terms pass 1, PDF path (terms_ingestion.py::extract_document): the
  per-chunk user message. Page numbers are excerpt-relative and
  _offset_pages adds the chunk offset back (CLAUDE.md, Asset Terms
  Extraction).
variables: [filename, first, last, total_pages]
---
Document filename: {{ filename }}
This is {% if total_pages %}pages {{ first }}-{{ last }} of {{ total_pages }}{% else %}the document{% endif %}.
Report `page` as the page number WITHIN THIS EXCERPT, counting its first page as 1.

Extract every field present. OMIT absent fields.
