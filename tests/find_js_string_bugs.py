"""Find Python lines inside DASHBOARD_HTML where `\\'` (backslash-quote) is used inside
a JS single-quoted string literal — which Python eats as just `'`, breaking the JS string.
"""
from pathlib import Path
import re

src = Path("dashboard/app.py").read_text(encoding="utf-8")
lines = src.splitlines()

# Heuristic: find lines that have BOTH:
#   - 1 occurrence of the pattern: '<some chars>\'  (Python source: backslash then quote)
#     when NOT preceded by another backslash
# We restrict to lines after DASHBOARD_HTML starts (~1188) and before its end.
start = None
for i, ln in enumerate(lines, 1):
    if ln.startswith('DASHBOARD_HTML'):
        start = i
        break

print(f"DASHBOARD_HTML starts at line {start}")

# In Python source files we read with `read_text`, a single backslash + quote
# is literally those two characters in the source: \  '.
suspect_count = 0
for i, ln in enumerate(lines, 1):
    if start and i < start:
        continue
    # Mask all \\ pairs (two literal backslashes) so single \ becomes detectable
    masked = ln.replace("\\\\", "@@")
    # Now look for \ followed by ' (i.e. literal backslash-quote in source)
    if re.search(r"\\'", masked):
        # Skip raw lookalikes inside Python string ops the dev actually wants:
        # e.g. inside docstrings, log messages — but we need to know exactly.
        suspect_count += 1
        if suspect_count <= 25:
            print(f"L{i}: {ln[:200].rstrip().encode('ascii', 'replace').decode('ascii')}")

print(f"\nTotal suspect lines: {suspect_count}")
