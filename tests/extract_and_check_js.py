"""
Extract <script> contents from served dashboard HTML and run Node to find SyntaxError.
"""
import re
import subprocess
import sys
from pathlib import Path

HTML = Path("tests/dashboard_served.html")
JS_OUT = Path("tests/dashboard_extracted.js")

html = HTML.read_text(encoding="utf-8")

# Find the main <script>...</script> block (not the small ones)
matches = list(re.finditer(r"<script[^>]*>(.+?)</script>", html, re.DOTALL))
print(f"Found {len(matches)} <script> blocks")

# Take the biggest
biggest = max(matches, key=lambda m: len(m.group(1)))
js = biggest.group(1)
JS_OUT.write_text(js, encoding="utf-8")
print(f"Wrote {len(js)} chars to {JS_OUT}")

# Find HTML line where script starts
script_start_pos = biggest.start()
html_line_of_script_start = html[:script_start_pos].count("\n") + 1
print(f"<script> tag starts at HTML line ~{html_line_of_script_start}")

# Run node --check to find syntax error
try:
    r = subprocess.run(
        ["node", "--check", str(JS_OUT)],
        capture_output=True,
        timeout=15,
    )
    print(f"\nnode --check exit: {r.returncode}")
    Path("tests/node_stdout.txt").write_bytes(r.stdout)
    Path("tests/node_stderr.txt").write_bytes(r.stderr)
    stdout = r.stdout.decode("utf-8", errors="replace").encode("ascii", "replace").decode("ascii")
    stderr = r.stderr.decode("utf-8", errors="replace").encode("ascii", "replace").decode("ascii")
    print("STDOUT (ascii-safe):")
    print(stdout[:1500])
    print("STDERR (ascii-safe):")
    print(stderr[:3000])
except FileNotFoundError:
    print("node not found; trying esbuild or python-based AST check")
    sys.exit(1)
