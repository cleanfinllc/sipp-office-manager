#!/usr/bin/env python3
"""eval_om_agent.py — replay closed tickets through the agent (read-only).

For each closed ticket, reconstruct decision points from ``dispatch_log``,
``incident_evidence`` and the ticket's timestamps, then run the agent AS OF each
point and compare its top proposal with what actually happened.

  python scripts/eval_om_agent.py --limit 20 --out tests/eval/om_agent/local/report.txt

Tenant-derived output goes to a GITIGNORED path. A small synthetic golden set
lives in ``tests/eval/om_agent/fixtures/`` and is exercised by a unit test with
a fake LLM, so the harness itself is tested in CI.

Nothing here writes: every case is built with ``as_of`` and every run is
``dry_run=True``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import structlog

from core.om_agent.eval import (
    DecisionPoint,
    before,
    format_report,
    idle_points,
    map_reality,
    replay,
)

logger = structlog.get_logger(__name__)

LOCAL_DIR = _ROOT / "tests" / "eval" / "om_agent" / "local"


def decision_points(conn, limit: int = 20,
                    incident_ids: list[int] | None = None) -> list[DecisionPoint]:
    """Reconstruct (as_of, what actually happened) from the ticket's record.

    Each point is the instant BEFORE reality acted (``before``): the event's own
    time would put the very dispatch being predicted inside the case. Between
    detection and the first real action the agent is also asked every morning
    (``idle_points``) — reality did nothing on those days, so any action it
    proposes there is an "acted earlier" case.
    """
    if incident_ids:
        marks = ", ".join("?" for _ in incident_ids)
        rows = conn.execute(
            "SELECT incident_id, detected_at, closed_at FROM incident_tracker "
            f" WHERE status = 'CLOSED' AND incident_id IN ({marks}) "
            " ORDER BY incident_id", list(incident_ids)).fetchall()
    else:
        # NULLS LAST: Postgres sorts NULL first under DESC, and production's
        # legacy closed tickets carry no closed_at and no events — the 20
        # "most recent" were all of them, so every replay scored 0 points.
        rows = conn.execute(
            "SELECT incident_id, detected_at, closed_at FROM incident_tracker "
            " WHERE status = 'CLOSED' ORDER BY closed_at DESC NULLS LAST, "
            "       incident_id DESC LIMIT ?",
            (limit,)).fetchall()
    points: list[DecisionPoint] = []
    for row in rows:
        incident_id = row["incident_id"]
        events = conn.execute(
            "SELECT action, sent_at AS at FROM dispatch_log "
            " WHERE incident_id = ? AND sent_at IS NOT NULL "
            " UNION ALL "
            "SELECT kind, created_at AS at FROM incident_evidence "
            " WHERE incident_id = ? AND created_at IS NOT NULL "
            " ORDER BY at", (incident_id, incident_id)).fetchall()
        real = []
        for event in events:
            action = map_reality(event["action"])
            if not action:
                continue
            real.append(DecisionPoint(
                incident_id=incident_id,
                as_of=before(event["at"]),
                reality_action=action,
                source=f"{event['action']}@{event['at']}"))
        first_event = events[0]["at"] if events else row["closed_at"]
        if row["detected_at"] and first_event:
            points.extend(idle_points(incident_id, row["detected_at"], first_event))
        points.extend(real)
    return points


def prompt_at_ref(ref: str) -> str:
    """The case agent's system prompt exactly as it was at git ``ref``.

    A prompt change is replayed against its predecessor before it ships
    (``--prompt-ref``). Since 2026-11-12 the prompt is
    ``config/prompts/om_case_agent.md``; before that it was the
    ``SYSTEM_PROMPT`` literal in ``core/om_agent/prompt.py``, read by AST —
    never by executing code from another revision.
    """
    import ast
    import subprocess
    import tempfile

    def _show(path: str) -> str | None:
        r = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=_ROOT,
                           capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else None

    from core import prompts
    text = _show("config/prompts/om_case_agent.md")
    if text is not None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "om_case_agent.md"
            path.write_text(text, encoding="utf-8", newline="\n")
            return str(prompts._parse(path).render())
    source = _show("core/om_agent/prompt.py")
    if source is None:
        raise SystemExit(f"no case-agent prompt at {ref!r}")
    for node in ast.parse(source).body:
        if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "SYSTEM_PROMPT" for t in node.targets)
                and isinstance(node.value, ast.Constant)):
            return node.value.value
    raise SystemExit(f"no SYSTEM_PROMPT literal in core/om_agent/prompt.py at {ref!r}")


def run_fn_factory(conns, conn, config, system_prompt: str | None = None):
    """A replay runner: build the case as of the point, decide, return actions.

    ``system_prompt`` replays a different prompt (default: the tracked one).
    """
    from core.om_agent.graph import run_case
    from core.om_case.case_file import build_case_file

    prompt_kw = {"system_prompt": system_prompt} if system_prompt is not None else {}

    state = {"conn": conn}

    def _build(point):
        return build_case_file(point.incident_id, conns=conns, mail=None,
                               as_of=point.as_of)

    def _run(point: DecisionPoint) -> tuple[list[str], int, list[dict]] | None:
        try:
            case = _build(point)
        except Exception as exc:  # noqa: BLE001 - reconnect once on a dropped link
            if type(exc).__name__ not in ("OperationalError", "InterfaceError"):
                raise
            # A 200-point replay outlives a Cloud SQL connection now and then
            # (2026-11-12: both runs died ~180 calls in on "server closed the
            # connection"); one dropped link must not throw away the run.
            import time
            from db.connection import get_connection
            for attempt in range(3):
                time.sleep(5 * (attempt + 1))
                try:
                    conns.om = get_connection("om")
                    conns.ap = get_connection("ap")
                    state["conn"] = conns.om
                    case = _build(point)
                    break
                except Exception as again:  # noqa: BLE001
                    if type(again).__name__ not in ("OperationalError", "InterfaceError") \
                            or attempt == 2:
                        raise
        result = run_case(case=case, conn=state["conn"], config=config,
                          trigger="replay", trigger_key=f"{point.as_of}",
                          dry_run=True, **prompt_kw)
        if result.status in ("degraded", "failed", "skipped"):
            return None        # not scored: see ReplayReport.unavailable
        actions = [p.get("action") for p in result.proposals if p.get("allowed")]
        blocked = [{"action": p.get("action"), "reason": p.get("blocked_reason", "")}
                   for p in result.proposals if p.get("allowed") is False]
        usage = result.usage or {}
        tokens = int(usage.get("prompt_tokens") or 0) + int(usage.get("output_tokens") or 0)
        return actions, tokens, blocked

    return _run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=20,
                        help="closed tickets to replay")
    parser.add_argument("--out", default="", help="report path (gitignored dir)")
    parser.add_argument("--json", action="store_true", help="also write JSON")
    parser.add_argument("--incident", type=int, action="append", default=[],
                        help="replay these closed tickets (repeatable) instead "
                             "of the --limit most recently closed")
    parser.add_argument("--prompt-ref", default="",
                        help="replay the case-agent prompt as it was at this git "
                             "ref (e.g. main) instead of the working tree's")
    args = parser.parse_args()

    from core.om_agent.graph import config as agent_config
    from core.om_case.case_file import Connections
    from db.connection import get_connection

    conns = Connections(om=get_connection("om"), ap=get_connection("ap"))
    points = decision_points(conns.om, limit=args.limit,
                             incident_ids=args.incident or None)
    if not points:
        print("no closed tickets with decision points — nothing to replay")
        return 0

    from core.prompts import sha256_text
    system_prompt = prompt_at_ref(args.prompt_ref) if args.prompt_ref else None
    report = replay(points, run_fn_factory(conns, conns.om, agent_config(),
                                           system_prompt=system_prompt),
                    dry_run=True)
    from core.om_agent.prompt import SYSTEM_PROMPT
    used = system_prompt if system_prompt is not None else str(SYSTEM_PROMPT)
    text = (f"prompt: {args.prompt_ref or 'working tree'} "
            f"sha256={sha256_text(used)[:12]}\n" + format_report(report))
    print(text)

    out_dir = Path(args.out).parent if args.out else LOCAL_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    path = Path(args.out) if args.out else out_dir / "report.txt"
    path.write_text(text + "\n", encoding="utf-8")
    if args.json:
        (path.with_suffix(".json")).write_text(
            json.dumps(report.as_dict(), indent=2), encoding="utf-8")
    print(f"\nreport: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
