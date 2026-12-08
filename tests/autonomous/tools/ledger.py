#!/usr/bin/env python3
"""ledger.py — append-only findings ledger + rendered markdown report.

append [--session <id>] --scenario <id> --severity <low|medium|high> \
       [--browser-evidence "..."] [--log-evidence "..."] [--revision <name>] \
       [--suspect-files a.py,b.py] [--patch-status pending] [--regression-test <path>]
       -- Append ONE record to findings/<session_id>.jsonl (never rewritten).

report [--session <id>] — render findings/<session_id>.md from the JSONL.

Every confirmed defect leaves a ledger record so the work compounds across
sessions. Findings from production contain real tenant data — the whole
findings/ tree is gitignored (docs/internal/CLINE_PROMPT_AUTONOMOUS_TEST.md safety
rails; guarded in .gitignore and verified with `git status --porcelain`).
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FINDINGS = ROOT / "tests" / "autonomous" / "findings"
FIELDS = [
    "id", "session", "scenario", "severity", "browser_evidence",
    "log_evidence", "revision", "suspect_files", "patch_status",
    "regression_test", "created_at",
]


def _jsonl(session: str) -> Path:
    FINDINGS.mkdir(parents=True, exist_ok=True)
    return FINDINGS / f"{session}.jsonl"


def _next_id(session: str) -> str:
    path = _jsonl(session)
    if not path.exists():
        return "F-1"
    n = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if str(rec.get("id", "")).startswith("F-"):
                n = max(n, int(str(rec["id"])[2:]))
        except (json.JSONDecodeError, KeyError, ValueError):
            continue
    return f"F-{n + 1}"


def append_record(record: dict) -> str:
    """Append one record, return its id. ``session`` is required."""
    session = record.get("session") or "default"
    record["id"] = record.get("id") or _next_id(session)
    record["created_at"] = record.get("created_at") or datetime.now(timezone.utc).isoformat()
    path = _jsonl(session)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    return record["id"]


def load_records(session: str) -> list[dict]:
    path = _jsonl(session)
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def render_report(session: str) -> str:
    """Markdown report for a session. Returns the markdown text."""
    records = load_records(session)
    lines = [f"# Autonomous findings — {session}", ""]
    if not records:
        lines += ["No findings recorded.", ""]
    else:
        for rec in records:
            lines += [
                f"## {rec.get('id', '?')} — {rec.get('scenario', '?')} "
                f"({rec.get('severity', 'unknown')})",
                "",
                f"- **Revision:** {rec.get('revision') or 'unknown'}",
                f"- **Patch status:** {rec.get('patch_status') or 'pending'}",
                f"- **Regression test:** {rec.get('regression_test') or 'none'}",
                f"- **Suspect files:** {rec.get('suspect_files') or 'unknown'}",
                f"- **Browser evidence:** {rec.get('browser_evidence') or '—'}",
                f"- **Log evidence:** {rec.get('log_evidence') or '—'}",
                "",
            ]
    md = "\n".join(lines)
    (FINDINGS / f"{session}.md").write_text(md, encoding="utf-8")
    return md


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("append", help="append one finding record")
    sp.add_argument("--session", required=True)
    sp.add_argument("--scenario", required=True)
    sp.add_argument("--severity", default="medium",
                    choices=["low", "medium", "high", "critical"])
    sp.add_argument("--browser-evidence", default="")
    sp.add_argument("--log-evidence", default="")
    sp.add_argument("--revision", default="")
    sp.add_argument("--suspect-files", default="")
    sp.add_argument("--patch-status", default="pending")
    sp.add_argument("--regression-test", default="")
    sp.set_defaults(handler=lambda a: _cmd_append(a))

    sp = sub.add_parser("report", help="render findings/<session>.md")
    sp.add_argument("--session", required=True)
    sp.set_defaults(handler=lambda a: print(render_report(a.session)))

    args = p.parse_args()
    args.handler(args)
    return 0


def _cmd_append(args) -> None:
    record = {
        "session": args.session,
        "scenario": args.scenario,
        "severity": args.severity,
        "browser_evidence": args.browser_evidence,
        "log_evidence": args.log_evidence,
        "revision": args.revision,
        "suspect_files": args.suspect_files,
        "patch_status": args.patch_status,
        "regression_test": args.regression_test,
    }
    rid = append_record(record)
    print(f"appended {rid} to {_jsonl(args.session)}")


if __name__ == "__main__":
    raise SystemExit(main())
