---
id: ap_vendor_map_folder
description: >-
  build-vendor-map.py::_call_gemini_for_folder: one folder's name, vendor,
  PDF sample and the known LLC list (data), plus the JSON shape to return.
variables: [folder_name, vendor_name, pdf_text, llcs]
---
Folder name: "{{ folder_name }}"
Vendor (already identified): "{{ vendor_name }}"
PDF text sample:
---
{{ pdf_text or "(none)" }}
---
Known LLC entities (these are the CLIENTS, not the vendor):
{{ llcs }}

{
  "function_category": "One of: Legal | OM | Insurance | Engineering | Finance | Development | Accounting | General",
  "related_llc": "Full Project Co if this folder is project-specific, else null"
}
