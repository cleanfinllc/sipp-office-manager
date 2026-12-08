---
id: covenant_extract_chunk
description: >-
  scripts/extract_covenants.py::extract_from_pdf: the per-chunk user
  message. Many pages legitimately impose no covenant; an empty list is a
  valid answer.
variables: [filename, first, last, total_pages]
---
Document filename: {{ filename }}
This is pages {{ first }}-{{ last }} of {{ total_pages }}.

Extract every coverage ratio covenant these pages impose. Return an empty list if they impose none — many pages legitimately do not.
