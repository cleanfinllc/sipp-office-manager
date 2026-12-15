"""What a ``docker build .`` would ship — and whether any of it is a secret.

Every image from 2026-08-14 to 2026-11-12 carried an AWS access-key CSV,
``plaid-config.json`` (client secret + access tokens) and a Pulumi stack
backup, because ``.dockerignore`` excluded ``credentials/`` but not the
secret-shaped files inside ``config/local/``. ``config/local/`` itself must be
baked (the cloud reads tenant config from it), so a directory rule cannot be
the fix: the build has to look at what it is about to send.

``context_files(root)`` applies ``.dockerignore`` with Docker's own semantics
(moby/patternmatcher):

* a pattern is matched against the path relative to the context root, and a
  file is excluded when the pattern matches the file OR any parent directory;
* ``*`` and ``?`` never cross ``/``; ``**`` matches any number of directories —
  so ``*.csv`` matches the ROOT only, unlike ``.gitignore``;
* ``!pattern`` re-includes, and the LAST matching pattern wins.

``secret_findings(root)`` scans the shipped files for credential shapes. It
reports the rule and the path, never the value. ``deploy.py --action build``
refuses to build when it finds anything.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

MAX_SCAN_BYTES = 2_000_000


@dataclass(frozen=True)
class _Rule:
    regex: re.Pattern
    negate: bool


def _translate(pattern: str) -> re.Pattern:
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 2] == "**":
                i += 2
                if i < len(pattern) and pattern[i] == "/":
                    out.append("(?:.*/)?")
                    i += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1:end]
                if body.startswith("^"):
                    body = "!" + body[1:]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = end
        elif c == "\\" and i + 1 < len(pattern):
            i += 1
            out.append(re.escape(pattern[i]))
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out) + r"\Z")


def parse_dockerignore(text: str) -> list[_Rule]:
    rules = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        if negate:
            line = line[1:].strip()
        line = os.path.normpath(line).replace(os.sep, "/").lstrip("/")
        if line in (".", ""):
            continue
        rules.append(_Rule(_translate(line), negate))
    return rules


def is_excluded(rel_path: str, rules: list[_Rule]) -> bool:
    """Docker's MatchesOrParentMatches with last-match-wins."""
    parts = rel_path.strip("/").split("/")
    candidates = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    excluded = False
    for rule in rules:
        if any(rule.regex.match(c) for c in candidates):
            excluded = not rule.negate
    return excluded


def context_files(root: Path) -> list[str]:
    """Relative paths of every file ``docker build root`` would send."""
    root = Path(root)
    ignore = root / ".dockerignore"
    rules = parse_dockerignore(ignore.read_text(encoding="utf-8")) if ignore.exists() else []
    shipped = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        # Prune only directories no negation could reach back into.
        has_negation = any(r.negate for r in rules)
        if not has_negation:
            dirnames[:] = [d for d in dirnames
                           if not is_excluded(f"{rel_dir}/{d}".lstrip("/"), rules)]
        for name in filenames:
            rel = f"{rel_dir}/{name}".lstrip("/")
            if not is_excluded(rel, rules):
                shipped.append(rel)
    return sorted(shipped)


# ── Secret shapes ─────────────────────────────────────────────────────────────

_AWS_KEY_ID = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PULUMI_SECURE = re.compile(r"^\s*[\w.:-]+:\s*\n?\s*secure:\s*\S{16,}", re.M)
_SECRET_KEY_NAME = re.compile(
    r"(?:client_)?secret|secret_access_key|password|passwd|private_key|"
    r"(?:access|refresh|id)_tokens?|api_?key|private_key_id", re.I)
_PLACEHOLDER = re.compile(r"CHANGE_ME|^\$\{|^<.*>$|^x+$|^\*+$|example", re.I)
# Documentation shapes that look like secrets and are not: AWS's own
# published example key id.
_KNOWN_EXAMPLES = frozenset({"AKIAIOSFODNN7EXAMPLE"})


def _json_secret_keys(data, path="") -> list[str]:
    hits = []
    if isinstance(data, dict):
        for key, value in data.items():
            here = f"{path}.{key}"
            if isinstance(key, str) and _SECRET_KEY_NAME.fullmatch(key):
                if isinstance(value, str):
                    v = value.strip()
                    if len(v) >= 8 and not _PLACEHOLDER.search(v):
                        hits.append(here)
                elif isinstance(value, (dict, list)) and value:
                    leaves = json.dumps(value)
                    if not _PLACEHOLDER.search(leaves) and len(leaves) > 16:
                        hits.append(here)
            hits += _json_secret_keys(value, here)
    elif isinstance(data, list):
        for item in data:
            hits += _json_secret_keys(item, f"{path}[]")
    return hits


def scan_text(rel: str, text: str) -> list[str]:
    """Rule names that fire on one file's text. Never returns the value."""
    found = []
    ids = set(_AWS_KEY_ID.findall(text)) - _KNOWN_EXAMPLES
    if ids:
        found.append("aws-access-key-id")
    if _PRIVATE_KEY.search(text):
        found.append("private-key")
    if rel.endswith((".yaml", ".yml", ".backup")) and _PULUMI_SECURE.search(text):
        found.append("pulumi-secure-value")
    if rel.endswith(".json"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if data is not None:
            keys = _json_secret_keys(data)
            if keys:
                found.append("json-secret-field " + ",".join(sorted(set(keys))[:5]))
    return found


def secret_findings(root: Path, files: list[str] | None = None) -> list[str]:
    """``"<path>: <rule>"`` for every shipped file holding a secret shape."""
    root = Path(root)
    findings = []
    for rel in files if files is not None else context_files(root):
        path = root / rel
        try:
            if path.stat().st_size > MAX_SCAN_BYTES:
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\0" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        findings += [f"{rel}: {rule}" for rule in scan_text(rel, text)]
    return findings


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    findings = secret_findings(root)
    for line in findings:
        print(f"  SECRET IN BUILD CONTEXT: {line}")
    if findings:
        print(f"  {len(findings)} secret-shaped file(s) would ship in the image. "
              "Add them to .dockerignore (use ** — `*.x` matches the root only).")
        return 1
    print("  build context: no secret-shaped files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
