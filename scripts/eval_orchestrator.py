#!/usr/bin/env python3
"""Replay golden chat requests through the orchestrator and grade the answers.

    python3 scripts/eval_orchestrator.py                 # every case
    python3 scripts/eval_orchestrator.py --case site-cf-workflow -v
    python3 scripts/eval_orchestrator.py --no-mail       # skip the mailbox

READ-ONLY: every turn runs with ``persist=False`` — nothing is written to
``orchestrator_turns`` / ``orchestrator_actions``, and proposals are graded,
never approved. It reads the live databases and (unless ``--no-mail``) the
mailbox, and spends one planner call per case (more for ``freeform``).

Cases come from ``config_loader.get_config("orchestrator-golden")``: the real
ones live in ``config/local/orchestrator-golden.json`` (gitignored: they name
tenant vendors, sites and invoice numbers); the tracked template shows the
shape. A prompt or recipe change is replayed here before it ships, the same
rule as ``scripts/eval_om_agent.py`` for the case agent.

Exit 0 = every case passed, 2 = at least one failed, 1 = crashed.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _subset(want: dict, got: dict) -> list[str]:
    errs = []
    for k, v in (want or {}).items():
        g = (got or {}).get(k)
        if isinstance(v, str) and isinstance(g, str):
            if v.strip().lower() != g.strip().lower():
                errs.append(f"param {k}: want {v!r}, got {g!r}")
        elif g != v:
            errs.append(f"param {k}: want {v!r}, got {g!r}")
    return errs


def _action_matches(want: dict, got: dict) -> bool:
    if want.get("action") != got.get("action"):
        return False
    if want.get("status") and want["status"] != got.get("status"):
        return False
    for k, v in (want.get("args") or {}).items():
        g = (got.get("args") or {}).get(k)
        if isinstance(v, list):
            if sorted(v) != sorted(g or []):
                return False
        elif g != v:
            return False
    return True


def grade(case: dict, out: dict) -> list[str]:
    """Failures for one case (empty = pass). Pure: unit-tested."""
    exp = case.get("expect") or {}
    errs: list[str] = []
    if exp.get("recipe") and out.get("recipe") != exp["recipe"]:
        errs.append(f"recipe: want {exp['recipe']}, got {out.get('recipe')}")
    if exp.get("recipe_in") and out.get("recipe") not in exp["recipe_in"]:
        errs.append(f"recipe: want one of {exp['recipe_in']}, got {out.get('recipe')}")
    errs += _subset(exp.get("params") or {}, out.get("params") or {})
    text = (out.get("response") or "").lower()
    for s in exp.get("contains") or []:
        if s.lower() not in text:
            errs.append(f"answer lacks {s!r}")
    for s in exp.get("not_contains") or []:
        if s.lower() in text:
            errs.append(f"answer contains {s!r}")
    actions = out.get("actions") or []
    for want in exp.get("actions") or []:
        if not any(_action_matches(want, a) for a in actions):
            errs.append(f"missing action {json.dumps(want, sort_keys=True)}")
    allowed = [a for a in actions if a.get("status") != "blocked"]
    for name in exp.get("forbid_actions") or []:
        if any(a.get("action") == name for a in allowed):
            errs.append(f"proposed forbidden action {name}")
    return errs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--case", action="append", default=[], help="run only this case id")
    ap.add_argument("--no-mail", action="store_true", help="do not search the mailbox")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every answer")
    args = ap.parse_args(argv)

    from core.config_loader import get_config
    from core.orchestrator.service import TurnRequest, config, handle
    from db.connection import get_connection

    cases = [c for c in (get_config("orchestrator-golden") or {}).get("cases", [])
             if not args.case or c.get("id") in args.case]
    cases = [c for c in cases if "CHANGE_ME" not in json.dumps(c)]
    if not cases:
        print("SIPP_NOT_CONFIGURED: no golden cases — copy config/orchestrator-golden.json "
              "to config/local/ and fill in real requests")
        return 0

    office = get_config("office-config") or {}
    agents = office.get("agents", {})
    cfg = config()
    failed = 0
    with ExitStack() as stack:
        conns = {k: stack.enter_context(get_connection(k)) for k in ("om", "ap", "office_manager")}
        for case in cases:
            t0 = time.time()
            req = TurnRequest(message=case["message"], intent=case.get("intent", ""),
                              actor="eval", roles=set(case.get("roles") or ["admin"]),
                              runnable_agents={k: set() for k in agents}, agents=agents)
            kw = {"mail_provider": None} if args.no_mail else {}
            try:
                out = handle(req, conns=conns, persist=False, cfg=cfg, **kw)
                errs = grade(case, out)
            except Exception as exc:  # noqa: BLE001 - one crashing case is a failure, not the end
                out, errs = {}, [f"crashed: {type(exc).__name__}: {exc}"]
            secs = time.time() - t0
            ok = not errs
            failed += 0 if ok else 1
            print(f"{'PASS' if ok else 'FAIL'}  {case['id']:<32} recipe={out.get('recipe')} "
                  f"actions={[a.get('action') + ':' + a.get('status', '') for a in out.get('actions') or []]} "
                  f"({secs:.1f}s, {sum((out.get('usage') or {}).values())} tok)")
            for e in errs:
                print(f"      - {e}")
            if args.verbose or errs:
                print("      " + (out.get("response") or "").replace("\n", "\n      ")[:4000])
    print(f"\n{len(cases) - failed}/{len(cases)} passed")
    return 2 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"eval_orchestrator crashed: {type(exc).__name__}: {exc}")
        sys.exit(1)
