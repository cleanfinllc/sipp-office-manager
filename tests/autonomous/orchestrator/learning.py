"""Closes the learning loop: the store informs a session, the session teaches it back.

Three jobs, in the order the loop needs them:

**Before a pass** — ``prioritise()`` orders the corpus by observed human
traffic. A scenario covering a tab twelve people use every day is worth
running before one covering a tab nobody has opened this month, because the
loop is capped at ``MAX_LOOPS`` passes and the cap should be spent where the
users are. ``coverage_gaps()`` names the endpoints humans hit that no scenario
covers — the hole a hand-written corpus structurally cannot see.

**During a pass** — ``context_for()`` retrieves what past sessions learned
about a live symptom and hands it to the decision engine as prompt context.

**After a pass** — ``record_pass()`` writes each finding back with its outcome,
so the next session starts where this one finished. This is the part that makes
the loop *improve* rather than merely repeat.

Two invariants, both inherited rather than re-argued:

- **Retrieved memory informs; it never decides.** ``decision._clamp`` still
  holds over anything this module supplies. A stored "benign last time" is
  context, not a bypass — otherwise a single mis-recorded outcome would
  silently pass the same red on every future run, which is a weakened check
  with a much longer half-life than usual.
- **Degrade to nothing, visibly.** No pgvector, no database, no usage rows →
  every function returns empty and the loop runs exactly as it did before.
  ``learning_status()`` reports which, so a session can say whether it ran
  with memory or without.
"""

from __future__ import annotations

import structlog

logger = structlog.get_logger(__name__)

# How far back human usage is considered relevant.
USAGE_WINDOW_DAYS = 30


def learning_status() -> dict:
    """What the learning layer can actually do right now.

    Reported at session start so a run with no memory is visibly a run with no
    memory, rather than one that quietly behaves like a first session forever.
    """
    status = {"vector_store": False, "usage_rows": 0, "reason": ""}
    try:
        from core.vector_store import get_vector_store
        store = get_vector_store()
        status["vector_store"] = bool(store.is_available())
        if not status["vector_store"]:
            # "Unreachable from this host" and "extension missing" are
            # different problems with different fixes — the store now says
            # which (2026-08-19: pgvector was installed all along; the
            # host's DB env was the actual gap).
            status["reason"] = (getattr(store, "availability_reason", "")
                                or "pgvector not available on office_manager_db")
    except Exception as exc:
        status["reason"] = f"vector store unavailable: {type(exc).__name__}"
    try:
        from core.usage_tracker import tab_traffic
        status["usage_rows"] = sum(int(r.get("hits") or 0)
                                   for r in tab_traffic(days=USAGE_WINDOW_DAYS))
    except Exception:
        pass
    if status["vector_store"] and not status["usage_rows"]:
        status["reason"] = ("vector store ready, but no dashboard_usage rows in "
                            f"the last {USAGE_WINDOW_DAYS} days — human-usage "
                            "prioritisation is inactive")
    return status


# ── Before a pass ────────────────────────────────────────────────────────────

def tab_weights(days: int = USAGE_WINDOW_DAYS) -> dict[str, int]:
    """Hits per dashboard tab from real human traffic. {} when unknown."""
    try:
        from core.usage_tracker import tab_traffic
        return {r["tab"]: int(r.get("hits") or 0)
                for r in tab_traffic(days=days) if r.get("tab")}
    except Exception:
        return {}


def prioritise(components: list, days: int = USAGE_WINDOW_DAYS) -> list:
    """Order the corpus by observed human traffic, heaviest tab first.

    Returns a NEW list; the input is not mutated. With no usage data the
    original order is preserved exactly — an unknown weight must not silently
    reshuffle the corpus into something arbitrary, because a stable order is
    what makes two passes comparable.
    """
    weights = tab_weights(days)
    if not weights:
        return list(components)
    indexed = list(enumerate(components))
    indexed.sort(key=lambda pair: (-weights.get(pair[1].tab, 0), pair[0]))
    return [comp for _, comp in indexed]


def coverage_gaps(components: list, days: int = USAGE_WINDOW_DAYS,
                  limit: int = 15) -> list[dict]:
    """Endpoints humans use that no scenario's telemetry block mentions.

    This is the corpus's blind spot stated as data. A hand-written corpus can
    only cover what someone thought of; usage says what was actually reached.
    Errors are listed first — an endpoint a real person got a 500 from is a
    defect with a witness.
    """
    try:
        from core.usage_tracker import error_paths, top_paths
    except Exception:
        return []

    covered: set[str] = set()
    for comp in components:
        for entry in comp.telemetry_paths or []:
            path = str(entry.get("path", "")).split("?", 1)[0]
            if path:
                covered.add(path)

    def _uncovered(rows: list[dict], kind: str) -> list[dict]:
        out = []
        for row in rows:
            path = str(row.get("path") or "")
            if not path.startswith("/api/"):
                continue
            if any(path.startswith(c) or c.startswith(path) for c in covered):
                continue
            out.append({
                "path": path, "tab": row.get("tab"), "kind": kind,
                "hits": int(row.get("hits") or 0),
                "users": int(row.get("users") or 0),
                "status": row.get("status"),
            })
        return out

    gaps = _uncovered(error_paths(days=days), "error")
    seen = {g["path"] for g in gaps}
    for gap in _uncovered(top_paths(days=days, limit=60), "usage"):
        if gap["path"] not in seen:
            gaps.append(gap)
            seen.add(gap["path"])
    return gaps[:limit]


# ── During a pass ────────────────────────────────────────────────────────────

def context_for(component, attempt) -> str:
    """Retrieved context for a live attempt, for the decision engine's prompt.

    "" when nothing is known. The engine must be able to tell "no memory of
    this" from "remembered as fine".
    """
    verdict = attempt.verdict
    if verdict is None or verdict.passed:
        return ""
    try:
        from core.rag_learning import context_block
        from tests.autonomous.orchestrator.decision import finding_signature
    except Exception:
        return ""

    findings = verdict.findings or []
    symptom = f"{component.scenario_id} {verdict.summary} " + " ".join(
        f"{f.get('type', '')} {f.get('path') or f.get('url') or ''}"
        for f in findings[:5]
    )
    signature = finding_signature(component.scenario_id, findings[0]) if findings else ""
    try:
        return context_block(symptom.strip(), signature=signature)
    except Exception as exc:
        logger.debug("learning context skipped", error=str(exc))
        return ""


# ── After a pass ─────────────────────────────────────────────────────────────

# Signatures already written, per session. `record_pass` runs after EVERY pass,
# and a finding that survives to pass 3 would otherwise be written three times
# — the store bloats without bound and semantic recall gets dominated by
# duplicates of whichever defect happened to persist longest. Keyed by session
# and bounded by session lifetime; a re-run under a new session id records the
# fresh outcome, which is the behaviour that makes the loop improve.
_WRITTEN: dict[str, set[str]] = {}


def forget_session(session_id: str) -> None:
    """Drop the per-session dedup set (tests, long-lived processes)."""
    _WRITTEN.pop(session_id, None)


def record_pass(components: list, session_id: str) -> int:
    """Write this pass's findings back with the outcome each reached.

    Returns the number of documents written. The outcome is derived from what
    the loop actually did, never from what the model wished: a component that
    ended green after failing is ``fixed``; one the engine retried and which
    then passed is ``transient``; one it escalated is ``real_defect``; one it
    matched to a documented pause is ``deliberate_pause``. A component still
    failing with no clear disposition is ``unknown`` — and ``unknown`` must
    stay distinct from ``benign``, or the store learns to excuse things it
    never actually diagnosed.
    """
    try:
        from core.rag_learning import record_finding
        from tests.autonomous.orchestrator.decision import finding_signature
    except Exception:
        return 0

    seen = _WRITTEN.setdefault(session_id, set())
    written = 0
    for comp in components:
        attempts = comp.attempts or []
        if not attempts:
            continue
        failing = [a for a in attempts if not a.verdict.passed]
        if not failing:
            continue
        last_failing = failing[-1]
        outcome = _outcome_for(comp, attempts, last_failing)
        decision = last_failing.decision

        for finding in (last_failing.verdict.findings or [])[:5]:
            signature = finding_signature(comp.scenario_id, finding)
            if signature in seen:
                continue
            symptom = (
                f"{finding.get('type', 'unknown')} on "
                f"{finding.get('path') or finding.get('url') or 'unknown path'} "
                f"(status {finding.get('status', 'n/a')}) — "
                f"{last_failing.verdict.summary}"
            )
            if record_finding(
                scenario_id=comp.scenario_id,
                signature=signature,
                symptom=symptom,
                outcome=outcome,
                severity=decision.severity if decision else "medium",
                session_id=session_id,
                decision_action=decision.action if decision else "",
                rationale=(decision.rationale if decision else "")[:400],
                suspect_files=decision.suspect_files if decision else [],
            ):
                seen.add(signature)
                written += 1

    if written:
        logger.info("Learning recorded", session=session_id, documents=written)
    return written


def _outcome_for(comp, attempts: list, last_failing) -> str:
    """Derive the outcome from what the loop DID, not from what it hoped."""
    decision = last_failing.decision
    if comp.passed:
        # It ended green. Whether that was a retry or a patch decides which.
        retried = any(a.decision and a.decision.action == "retry" for a in attempts)
        return "transient" if retried else "fixed"
    if decision is None:
        return "unknown"
    if decision.known_precedent:
        return "deliberate_pause"
    if decision.action in ("remediate", "escalate", "stop"):
        return "real_defect"
    return "unknown"


def refresh_human_journeys(days: int = USAGE_WINDOW_DAYS) -> int:
    """Re-aggregate dashboard usage into the store. Returns documents written."""
    try:
        from core.rag_learning import record_human_journeys
        return record_human_journeys(days=days)
    except Exception as exc:
        logger.debug("journey refresh skipped", error=str(exc))
        return 0
