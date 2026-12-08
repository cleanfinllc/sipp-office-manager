#!/usr/bin/env python3
"""tail_logs.py — read Cloud Run logs from the CLI using ADC.

Why this exists: in WSL2 the active gcloud account is the deploy service
account (sipp-runner), which has no logging.viewer permission, so
`gcloud logging read` fails. Application Default Credentials (ADC), however,
resolve to your user identity (admin@yourdomain.com) with full log access.
This script calls the Cloud Logging REST API with the ADC token, so it works
regardless of the pinned gcloud account and regardless of any stale browser
session in the Console.

Usage:
    python3 scripts/tail_logs.py                       # dashboard app logs, last 1h
    python3 scripts/tail_logs.py --job om-manager      # a Cloud Run job's logs
    python3 scripts/tail_logs.py --since 30m           # last 30 minutes
    python3 scripts/tail_logs.py --until 5m            # logs up to 5 minutes ago
    python3 scripts/tail_logs.py --grep error          # only lines containing 'error'
    python3 scripts/tail_logs.py --stream requests     # load-balancer request logs
    python3 scripts/tail_logs.py --stream all          # everything
    python3 scripts/tail_logs.py --json                # machine-readable: one JSON entry per line
    python3 scripts/tail_logs.py --follow              # live tail (poll every 3s)
    python3 scripts/tail_logs.py --limit 100           # more history

Streams (--stream):
    app       stderr + stdout (default) — your application + gunicorn output
    stderr    structlog JSON + gunicorn startup only
    stdout    gunicorn access logs + entrypoint messages only
    requests  Cloud Run / load-balancer httpRequest logs
    all       no logName filter
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent.parent.resolve()
LOGGING_URL = "https://logging.googleapis.com/v2/entries:list"

# logName suffixes (URL-encoded '/' as %2F, the form Cloud Logging stores)
_STREAM_LOGNAMES = {
    "stderr":   "run.googleapis.com%2Fstderr",
    "stdout":   "run.googleapis.com%2Fstdout",
    "requests": "run.googleapis.com%2Frequests",
}

# ── ANSI colour (only when stdout is a TTY) ──────────────────────────────────
_TTY = sys.stdout.isatty()
def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _TTY else text

_SEV_COLOUR = {
    "DEBUG": "2", "INFO": "32", "NOTICE": "36",
    "WARNING": "33", "ERROR": "31", "CRITICAL": "1;31",
    "ALERT": "1;31", "EMERGENCY": "1;31",
}


def _adc_token() -> str:
    """Fresh ADC access token, library-first.

    google.auth resolves every credential shape this script meets: the user
    ADC on a workstation, the deployer SA key via GOOGLE_APPLICATION_CREDENTIALS,
    and the metadata server INSIDE a Cloud Run job — where there is no gcloud
    binary at all, which is why the sipp-autotest job's log reads died with a
    FileNotFoundError before this leg existed (2026-08-20). The gcloud shell
    remains as fallback for hosts with a gcloud session but a broken ADC file.
    """
    try:
        import google.auth
        import google.auth.transport.requests as _gtr
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(_gtr.Request())
        if creds.token:
            return creds.token
    except Exception:
        pass
    r = subprocess.run(
        ["gcloud", "auth", "application-default", "print-access-token"],
        capture_output=True, text=True, shell=False,
    )
    tok = r.stdout.strip()
    if not tok:
        sys.exit(
            "ERROR: could not get an ADC token.\n"
            "Run: python3 scripts/wsl2-gcloud-auth.py --adc  (copy/paste flow — the browser form hangs on WSL2)\n"
            f"(stderr: {r.stderr.strip()})"
        )
    return tok


def _resolve_project(args) -> str:
    """Explicit --project wins; else the PROJECT_ID env; else sipp:projectId
    from Pulumi.{stack}.yaml; else the gcloud-configured project.

    The env leg is what works INSIDE a Cloud Run job: every job carries
    PROJECT_ID, while the stack yaml lives under infra/ — excluded from the
    image by design — and there is no gcloud binary. Without it the
    sipp-autotest job's every telemetry read died and 21/21 scenarios
    reported no_correlation against a healthy dashboard (2026-08-20)."""
    if args.project:
        return args.project
    env_project = os.environ.get("PROJECT_ID", "").strip()
    if env_project:
        return env_project
    stack_yaml = ROOT / "infra" / "gcp" / f"Pulumi.{args.stack}.yaml"
    if stack_yaml.exists():
        m = re.search(r"^\s*sipp:projectId\s*:\s*[\"']?([^\"'\n]+)",
                      stack_yaml.read_text(encoding="utf-8"), re.MULTILINE)
        if m:
            return m.group(1).strip()
    r = subprocess.run(["gcloud", "config", "get-value", "project"],
                       capture_output=True, text=True, shell=False)
    proj = r.stdout.strip()
    if proj and proj != "(unset)":
        return proj
    sys.exit("ERROR: could not resolve project. Pass --project <id>.")


def _parse_since(s: str) -> datetime:
    """'30m' / '2h' / '1d' / '90s' → an aware UTC datetime in the past.

    Also accepts an absolute RFC3339 / ISO timestamp (e.g.
    '2026-08-15T12:00:00Z' or with an explicit offset), so the autonomous
    harness's RFC3339 markers (telemetry.py mark) round-trip directly into
    --since / --until.
    """
    m = re.fullmatch(r"(\d+)\s*([smhd])", s.strip().lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[unit]
        return datetime.now(timezone.utc) - timedelta(**{delta: n})
    try:
        return datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        sys.exit(
            f"ERROR: bad --since/--until '{s}'. Use forms like 30m, 2h, 1d, 90s, "
            "or an absolute RFC3339 timestamp."
        )


def _build_filter(project: str, args, after: datetime, until: datetime | None = None) -> str:
    if args.job:
        resource = (
            'resource.type="cloud_run_job" '
            f'resource.labels.job_name="sipp-{args.job}"'
        )
    else:
        resource = (
            'resource.type="cloud_run_revision" '
            'resource.labels.service_name="sipp-dashboard"'
        )

    parts = [resource]

    # Stream selection
    if args.stream == "app":
        parts.append(
            f'(logName="projects/{project}/logs/{_STREAM_LOGNAMES["stderr"]}" OR '
            f'logName="projects/{project}/logs/{_STREAM_LOGNAMES["stdout"]}")'
        )
    elif args.stream in _STREAM_LOGNAMES:
        parts.append(f'logName="projects/{project}/logs/{_STREAM_LOGNAMES[args.stream]}"')
    # 'all' → no logName filter

    # Time window (RFC3339). --since is the lower bound (inclusive), --until the
    # upper bound (exclusive) — the same grammar as --since, resolved from now.
    parts.append(f'timestamp>="{after.strftime("%Y-%m-%dT%H:%M:%SZ")}"')
    if until:
        parts.append(f'timestamp<"{until.strftime("%Y-%m-%dT%H:%M:%SZ")}"')

    # Free-text grep (global search across indexed fields)
    if args.grep:
        parts.append(f'"{args.grep}"')

    # Trace ID filter. Cloud Logging lifts "logging.googleapis.com/trace" out of
    # the structured payload onto LogEntry.trace and removes it from
    # jsonPayload, so a jsonPayload filter on that key matches nothing at all.
    if args.trace:
        parts.append(f'trace:"{args.trace}"')

    # Label/execution name filter
    if args.label:
        parts.append(
            f'(jsonPayload.execution_name:"{args.label}" OR '
            f'jsonPayload.run_label:"{args.label}" OR '
            f'resource.labels.execution_name:"{args.label}")'
        )

    return " ".join(parts)


# Cloud Logging enforces a per-project "Read requests per minute" quota. A
# single tail_logs.py call rarely hits it; a caller that fans out across many
# scenarios in a short window (the autonomous orchestrator's 21-scenario
# corpus, each reading 2 streams) can — measured live 2026-08-18, five
# separate 429s during one gate-6 run. QUOTA_MAX_RETRIES gives a genuine burst
# a chance to clear before this becomes the caller's problem; it is bounded
# (worst case ~21s of backoff) so a call site with its own timeout budget
# (tests/cloud_auth.py's lesson: nothing here may block indefinitely) still
# gets a bounded worst case.
QUOTA_MAX_RETRIES = 3
QUOTA_BACKOFF_BASE = 3  # seconds; doubles each retry: 3, 6, 12


class QuotaExceeded(Exception):
    """Cloud Logging's read quota was exceeded and retries were exhausted.

    Deliberately a DIFFERENT failure mode from every other fetch error: an
    empty result because of a 429 means "we don't know", not "there is
    nothing there", and a caller that cannot tell the two apart reports a
    rate limit as a missing log entry — which is exactly how gate 6's
    2026-08-18 run turned a Cloud Logging quota exhaustion into 20 false
    "no telemetry correlation" findings.
    """


def _fetch(token: str, project: str, filt: str, page_size: int) -> list[dict]:
    body = json.dumps({
        "resourceNames": [f"projects/{project}"],
        "filter": filt,
        "orderBy": "timestamp desc",
        "pageSize": min(page_size, 1000),
    }).encode()
    req = urllib.request.Request(
        LOGGING_URL, data=body, method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    last_detail = ""
    for attempt in range(QUOTA_MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
            # API returns newest-first; flip to chronological for printing
            return list(reversed(data.get("entries", [])))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            if e.code != 429:
                # A genuine error (auth, permissions, malformed filter) must
                # stay loud immediately — only a quota 429 is worth a retry.
                sys.exit(f"ERROR: Logging API {e.code}: {detail}")
            last_detail = detail
            if attempt < QUOTA_MAX_RETRIES:
                time.sleep(QUOTA_BACKOFF_BASE * (2 ** attempt))
    raise QuotaExceeded(
        f"Logging API 429 after {QUOTA_MAX_RETRIES} retries: {last_detail[:300]}"
    )


def _format(entry: dict) -> str:
    ts = entry.get("timestamp", "")
    hms = ts[11:19] if len(ts) >= 19 else ts
    sev = entry.get("severity", "")
    if "jsonPayload" in entry:
        jp = entry["jsonPayload"]
        body = jp.get("message") or json.dumps(jp, separators=(",", ":"))
    else:
        body = entry.get("textPayload", "")
    sev_disp = _c(_SEV_COLOUR.get(sev, "0"), f"{sev:8}") if sev else " " * 8
    return f"{_c('2', hms)} {sev_disp} {body}"


def _emit(entry: dict, as_json: bool) -> None:
    """Print one entry as a JSON line (machine-readable) or the human format."""
    if as_json:
        print(json.dumps(entry, separators=(",", ":")))
    else:
        print(_format(entry))


def main() -> int:
    p = argparse.ArgumentParser(description="Tail Cloud Run logs via ADC (REST).")
    p.add_argument("--job", help="Cloud Run job short name (e.g. om-manager, rag-index). "
                                  "Omit for the dashboard service.")
    p.add_argument("--stream", default="app",
                   choices=["app", "stderr", "stdout", "requests", "all"],
                   help="Which log stream(s) to show (default: app = stderr+stdout)")
    p.add_argument("--since", default="1h", help="Look-back window: 30m, 2h, 1d, 90s (default 1h)")
    p.add_argument("--until", default=None,
                   help="Upper bound: 30m, 2h, 1d, 90s — resolved from now, exclusive "
                        "(default: no bound, i.e. through the present)")
    p.add_argument("--grep", help="Only show entries containing this text")
    p.add_argument("--trace", default=None, help="Filter by trace ID (substring match on logging.googleapis.com/trace)")
    p.add_argument("--label", default=None, help="Filter by execution name / run label")
    p.add_argument("--json", action="store_true",
                   help="Machine-readable output: one raw JSON entry per line")
    p.add_argument("--limit", type=int, default=50, help="Max entries to fetch (default 50)")
    p.add_argument("--follow", "-f", action="store_true", help="Live tail (poll every 3s)")
    p.add_argument("--project", help="GCP project id (default: resolve from --stack yaml)")
    p.add_argument("--stack", default="your-tenant", help="Pulumi stack to resolve project from (default your-tenant)")
    args = p.parse_args()

    project = _resolve_project(args)
    target = f"job sipp-{args.job}" if args.job else "service sipp-dashboard"
    print(_c("1", f"── {target} · stream={args.stream} · project={project} ──"), file=sys.stderr)

    after = _parse_since(args.since)
    until = _parse_since(args.until) if args.until else None
    token = _adc_token()
    try:
        entries = _fetch(token, project, _build_filter(project, args, after, until), args.limit)
    except QuotaExceeded as exc:
        # Exit code 2 is a DELIBERATE, distinct signal from the generic
        # sys.exit(...) (exit 1) used elsewhere in this file: callers like
        # tests/autonomous/tools/telemetry.py must be able to tell "the read
        # itself failed" apart from "read succeeded, nothing matched" (exit
        # 0, empty entries) or "a real error" (exit 1) — collapsing all three
        # into the same signal is what turned a rate limit into 20 false
        # "no telemetry correlation" findings on 2026-08-18.
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    for e in entries:
        _emit(e, args.json)

    if not args.follow:
        if not entries:
            print(_c("2", "(no matching entries in the window — widen --since/--until or --stream all)"),
                  file=sys.stderr)
        return 0

    # ── Follow mode ──────────────────────────────────────────────────────────
    last_ts = entries[-1]["timestamp"] if entries else after.strftime("%Y-%m-%dT%H:%M:%SZ")
    print(_c("2", "— following (Ctrl-C to stop) —"), file=sys.stderr)
    try:
        while True:
            time.sleep(3)
            token = _adc_token()  # cheap; keeps token fresh on long tails
            if until and datetime.now(timezone.utc) >= until:
                print(_c("2", f"— reached --until {until.isoformat()} — stopping —"),
                      file=sys.stderr)
                return 0
            # Re-derive an absolute 'after' from the last seen timestamp
            try:
                base = datetime.strptime(last_ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            except ValueError:
                base = datetime.now(timezone.utc) - timedelta(seconds=5)
            args_window = base + timedelta(seconds=1)
            try:
                new = _fetch(token, project, _build_filter(project, args, args_window, until), args.limit)
            except QuotaExceeded as exc:
                # Follow mode is long-running and resilient by design — skip
                # this poll and let the next one (3s later) try again, rather
                # than killing an otherwise-healthy tail over one rate limit.
                print(_c("33", f"— quota exceeded, skipping this poll: {exc} —"),
                      file=sys.stderr)
                continue
            for e in new:
                if e["timestamp"] > last_ts:
                    _emit(e, args.json)
                    last_ts = e["timestamp"]
    except KeyboardInterrupt:
        print(_c("2", "\n— stopped —"), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
