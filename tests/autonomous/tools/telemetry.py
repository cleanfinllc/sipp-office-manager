#!/usr/bin/env python3
"""telemetry.py — the correlation engine.

mark            — print an RFC3339 marker to record before an interaction
since <marker>  — shell scripts/tail_logs.py --json for the requests and app
                  streams and return a merged chronological view
correlate --path /api/... --status 500 --since <marker>
                — find the matching request-log entry, extract its trace, and
                  return every app-log entry sharing that trace (exact, post-0c)
                  or within ±2s on the same revision (fallback). Always reports
                  resource.labels.revision_name — a defect attributed to the
                  wrong revision is this repo's stale-image trap in cloud form.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

TAIL_LOGS = ROOT / "scripts" / "tail_logs.py"
FALLBACK_WINDOW_SECONDS = 2.0

# scripts/tail_logs.py exits 2 specifically when Cloud Logging's read quota
# was exceeded and its own bounded retries were exhausted — a DIFFERENT
# signal from exit 0 (read succeeded, maybe zero entries) or exit 1 (a real
# error: auth, permissions, malformed filter). Treating exit 2 like exit 1
# (WARN and return []) is what turned a rate limit into 20 false
# "no telemetry correlation" findings on 2026-08-18: correlate() reported
# correlation_quality="none" — indistinguishable from "genuinely nothing
# happened" — for every scenario whose log read got rate-limited.
TAIL_LOGS_QUOTA_EXCEEDED = 2


class QuotaExceeded(Exception):
    """A log stream could not be read because Cloud Logging's quota was
    exceeded. Distinct from "no matching entries" — see module docstring."""


def now_marker() -> str:
    """RFC3339 marker for telemetry.py mark."""
    return datetime.now(timezone.utc).isoformat()


def stream_entries(stack: str, stream: str, since: str, project: str | None,
                   until: str | None = None) -> list[dict]:
    """Raw entries from one Cloud Logging stream via scripts/tail_logs.py --json."""
    cmd = [sys.executable, str(TAIL_LOGS), "--stack", stack, "--stream", stream,
           "--json", "--since", since, "--limit", "2000"]
    if until:
        cmd += ["--until", until]
    if project:
        cmd += ["--project", project]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode == TAIL_LOGS_QUOTA_EXCEEDED:
        raise QuotaExceeded(r.stderr.strip()[:300] or "Cloud Logging read quota exceeded")
    if r.returncode != 0:
        print(f"WARN: tail_logs {stream} exited {r.returncode}: {r.stderr[:300]}",
              file=sys.stderr)
        return []
    entries = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def merged_view(stack: str, since: str, project: str | None,
                until: str | None = None,
                trace_filter: str | None = None,
                label_filter: str | None = None) -> list[dict]:
    """Chronological merge of the requests + app streams, with optional filtering."""
    entries = stream_entries(stack, "requests", since, project, until)
    entries += stream_entries(stack, "app", since, project, until)
    merged = sorted(entries, key=lambda e: e.get("timestamp", ""))
    if trace_filter:
        merged = [e for e in merged if trace_filter in entry_trace(e)]
    if label_filter:
        merged = [
            e for e in merged
            if label_filter in (
                e.get("resource", {}).get("labels", {}).get("execution_name", "")
                or e.get("jsonPayload", {}).get("execution_name", "")
                or e.get("jsonPayload", {}).get("run_label", "")
            )
        ]
    return merged


def entry_trace(entry: dict) -> str:
    """The trace resource name on a log entry — TOP-LEVEL ``trace`` first.

    ``logging.googleapis.com/trace`` is a Cloud Logging *special field*: when it
    appears in a structured payload the API lifts it onto ``LogEntry.trace`` and
    REMOVES it from ``jsonPayload``. Reading only the payload therefore never
    matches an app log written by ``core/logging_config._bind_cloud_trace`` —
    the exact join silently degraded to the +/-2s window it exists to replace,
    while still reporting itself as exact. The payload read is kept as a
    fallback for any producer whose entry was not normalised.
    """
    trace = entry.get("trace") or ""
    if trace:
        return trace
    return entry.get("jsonPayload", {}).get("logging.googleapis.com/trace", "") or ""


def _revision(entry: dict) -> str:
    return (entry.get("resource", {}).get("labels", {})
            .get("revision_name", "unknown-revision"))


def _ts(entry: dict) -> datetime:
    try:
        return datetime.fromisoformat(entry.get("timestamp", "").replace("Z", "+00:00"))
    except Exception:
        return datetime.now(timezone.utc) - timedelta(days=365)


def correlate(path: str, status: int | None, marker: str, stack: str,
              project: str | None, trace_filter: str | None = None,
              label_filter: str | None = None, page: int = 1,
              page_size: int = 500) -> dict:
    """Find request-log entries for ``path`` after ``marker`` and return the
    app-log entries that share their trace (exact) or fall back to ±2s on the
    same revision.

    Returns a dict with ``results``, ``correlation_quality``, ``page``, and
    ``entry_trace`` for each matched request. ``correlation_quality`` is
    ``exact`` / ``fallback`` (how app logs were joined), ``request`` (the
    request is in the request log and the handler logged nothing — not a
    defect), ``none`` (no matching request in Cloud Logging), or
    ``"unavailable"`` — the log READ failed (Cloud Logging quota exceeded),
    not "nothing was there". A caller scoring "unavailable" as though it were
    "none" reports a rate limit as a defect; verdict.py must not do that.
    """
    try:
        view = merged_view(stack, marker, project)
    except QuotaExceeded as exc:
        return {
            "results": [],
            "correlation_quality": "unavailable",
            "exact_matches": 0,
            "fallback_matches": 0,
            "page": page,
            "page_size": page_size,
            "total_matches": 0,
            "total_pages": 1,
            "quota_error": str(exc),
        }
    requests_entries = [e for e in view if e.get("httpRequest")]
    matches = []
    for e in requests_entries:
        req = e.get("httpRequest", {})
        url = req.get("requestUrl", "")
        if path and path not in url:
            continue
        if status is not None and req.get("status") != int(status):
            continue
        # --label filter (execution name in jsonPayload or labels)
        if label_filter:
            labels = e.get("resource", {}).get("labels", {})
            json_payload = e.get("jsonPayload", {})
            candidate = (
                labels.get("execution_name", "")
                or json_payload.get("execution_name", "")
                or json_payload.get("run_label", "")
            )
            if label_filter not in candidate:
                continue
        matches.append(e)

    # Paging
    total = len(matches)
    start = (page - 1) * page_size
    end = start + page_size
    page_matches = matches[start:end]

    results: list[dict] = []
    exact_matches = 0
    fallback_matches = 0
    for match in page_matches:
        trace = match.get("trace", "")
        # --trace filter
        if trace_filter and trace_filter not in trace:
            continue
        rev = _revision(match)
        # Always report the matched request-log entry itself — gate 4 needs
        # "the matching request-log entry with a revision name" even when no
        # app logs correlated (e.g. the handler returned without logging).
        results.append({
            "request": match.get("httpRequest", {}).get("requestUrl"),
            "request_status": match.get("httpRequest", {}).get("status"),
            "trace": trace,
            "revision": rev,
            "timestamp": match.get("timestamp"),
            "kind": "request-log",
            "entry_trace": trace or None,
            "entry": match,
        })
        pool, pool_kind = _correlation_pool(view, match, trace)
        for e in pool:
            results.append({
                "request": match.get("httpRequest", {}).get("requestUrl"),
                "request_status": match.get("httpRequest", {}).get("status"),
                "trace": trace,
                "revision": _revision(e),
                "timestamp": e.get("timestamp"),
                "kind": "app-log",
                "correlation": pool_kind,
                "entry_trace": entry_trace(e) or None,
                "entry": e,
            })
            if pool_kind == "exact":
                exact_matches += 1
            else:
                fallback_matches += 1

    # Dedup + chronological
    seen = set()
    out = []
    for r in sorted(results, key=lambda r: r.get("timestamp", "")):
        key = (r["timestamp"], json.dumps(r["entry"], sort_keys=True)[:200])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)

    # Quality reports HOW the app logs were joined, not whether the request
    # happened to carry a trace. The old form counted every +/-2s fallback hit
    # as exact and answered "exact" on 0 >= 0, so a time-window guess presented
    # itself as a trace-exact join — the cloud form of this repo's stale-image
    # trap, where a defect gets attributed with more confidence than was earned.
    #
    # "request": the request-log entry IS there and nothing logged on its
    # trace or near it. That is an ordinary quiet handler (most 200 reads log
    # nothing), not a logging gap. It used to be "none", so whether a healthy
    # page went yellow depended on an UNRELATED request happening to log
    # within the +/-2s fallback window: sipp-autotest exited red in 6 of 16
    # runs to 2026-12-08 on /api/om/incidents, /api/terms/<llc> and
    # /api/storage/* — each a 200 with a request-log entry and no app logs.
    # "none" now means only that Cloud Logging holds no matching request.
    request_logged = any(r["kind"] == "request-log" for r in out)
    if exact_matches:
        correlation_quality = "exact"
    elif fallback_matches:
        correlation_quality = "fallback"
    elif request_logged:
        correlation_quality = "request"
    else:
        correlation_quality = "none"

    return {
        "results": out,
        "correlation_quality": correlation_quality,
        "exact_matches": exact_matches,
        "fallback_matches": fallback_matches,
        "page": page,
        "page_size": page_size,
        "total_matches": total,
        "total_pages": max(1, (total + page_size - 1) // page_size),
    }


def _correlation_pool(view: list[dict], match: dict,
                      trace: str) -> tuple[list[dict], str]:
    """(app-log entries, how they were joined) — ``exact`` or ``fallback``.

    Exact means the app log carries the same trace as the request log. Falling
    back to the time window is legitimate (pre-0c revisions, a handler that
    logged outside the request context) but must be REPORTED as a fallback.
    """
    if trace:
        exact = [e for e in view
                 if not e.get("httpRequest") and entry_trace(e) == trace]
        if exact:
            return exact, "exact"
    return _fallback(view, match), "fallback"


def _fallback(view: list[dict], match: dict) -> list[dict]:
    """Entries within ±2s on the same revision — the pre-0c correlation."""
    t = _ts(match)
    rev = _revision(match)
    out = []
    for e in view:
        if e.get("httpRequest"):
            continue  # only app-log entries
        if _revision(e) != rev:
            continue
        if abs((_ts(e) - t).total_seconds()) <= FALLBACK_WINDOW_SECONDS:
            out.append(e)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("mark", help="print an RFC3339 marker")
    sp.set_defaults(handler=lambda a: print(now_marker()))

    sp = sub.add_parser("since", help="merged chronological view since a marker")
    sp.add_argument("marker")
    sp.add_argument("--trace", default=None, help="filter by trace ID")
    sp.add_argument("--label", default=None, help="filter by execution name / run label")
    sp.add_argument("--page", type=int, default=1, help="page number (default 1)")
    sp.add_argument("--page-size", type=int, default=500, help="results per page (default 500)")
    sp.set_defaults(handler=lambda a: _print_merged(a))

    sp = sub.add_parser("correlate", help="correlate a request path with app logs")
    sp.add_argument("--path", default="")
    sp.add_argument("--status", type=int, default=None)
    sp.add_argument("--since", required=True)
    sp.add_argument("--trace", default=None, help="filter by trace ID (exact)")
    sp.add_argument("--label", default=None, help="filter by execution name / run label")
    sp.add_argument("--page", type=int, default=1, help="page number (default 1)")
    sp.add_argument("--page-size", type=int, default=500, help="results per page (default 500)")
    sp.set_defaults(handler=lambda a: _print_correlate(a))

    for sp in (sub.choices["since"], sub.choices["correlate"]):
        sp.add_argument("--stack", default=None)
        sp.add_argument("--project", default=None)
    args = p.parse_args()
    if getattr(args, "stack", "") is None:
        from tests.target import default_stack
        args.stack = default_stack()
    args.handler(args)
    return 0


def _print_merged(args) -> None:
    for e in merged_view(
        args.stack, args.marker, args.project,
        trace_filter=args.trace, label_filter=args.label,
    ):
        print(json.dumps(e, separators=(",", ":")))


def _print_correlate(args) -> None:
    result = correlate(
        args.path, args.status, args.since, args.stack, args.project,
        trace_filter=args.trace, label_filter=args.label,
        page=args.page, page_size=args.page_size,
    )
    results = result["results"]
    if result.get("correlation_quality") == "unavailable":
        print(f"UNAVAILABLE — could not read logs: {result.get('quota_error', 'unknown error')}",
              file=sys.stderr)
        return
    if not results:
        print("no matching request-log entries found", file=sys.stderr)
        return
    req = [r for r in results if r["kind"] == "request-log"]
    app = [r for r in results if r["kind"] == "app-log"]
    print(f"{len(req)} request-log match(es) [{len({r['revision'] for r in req})} revision(s)], "
          f"{len(app)} correlated app-log entr(ies):", file=sys.stderr)
    print(f"correlation_quality={result['correlation_quality']} "
          f"(exact={result['exact_matches']} fallback={result['fallback_matches']})",
          file=sys.stderr)
    print(f"page={result['page']}/{result['total_pages']} total={result['total_matches']}",
          file=sys.stderr)
    for r in results:
        print(json.dumps(r["entry"], separators=(",", ":")))


if __name__ == "__main__":
    raise SystemExit(main())
