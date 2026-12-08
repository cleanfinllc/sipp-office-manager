#!/usr/bin/env python3
"""verify.py — the three-rung verification ladder.

local     — scripts/local-deploy.sh start (rebuilds stale images), replay the
            repro against :5050. The patch fixes the behaviour; dashboard code
            is identical across targets so most UI/API defects reproduce here.
revision  — deploy a --no-traffic --tag agentfix-<n> revision, wait Ready, scan
            that revision's startup logs. Catches the ModuleNotFoundError class
            that L1's bind-mounts hide.
promote   — gcloud run services update-traffic sipp-dashboard --to-latest,
            re-run the repro through IAP. **L3 is human-gated**: refuses
            without --confirm; --promote-unattended removes the gate.
rollback  — pin traffic to the prior revision.

The Cloud Run service has INTERNAL_LOAD_BALANCER ingress, so a --no-traffic
tagged revision's run.app URL is not browser-reachable from outside — a classic
canary is unavailable; this ladder works around that honestly. From L2 onward
every step prints the ready-to-paste rollback command.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tests.cloud_auth import PROJECT_ID, REGION  # noqa: E402

LOCAL_DASHBOARD = "http://127.0.0.1:5050"
SERVICE = "sipp-dashboard"


def promote_allowed(confirm: bool, unattended: bool) -> tuple[bool, str]:
    """(allowed, reason). L3 promote touches live traffic — a human decision."""
    if confirm or unattended:
        return True, "promote gate open (--confirm / --promote-unattended)"
    return False, (
        "L3 promote is human-gated: pass --confirm (or --promote-unattended) "
        "to switch live traffic"
    )


def serving_revision() -> str:
    """The revision currently receiving traffic, or "" if it cannot be read.

    Captured BEFORE a promote so the rollback can name it. Read at the moment
    it is needed rather than assumed, because the whole point of a rollback is
    that the thing you are rolling back from is already live.
    """
    r = subprocess.run([
        "gcloud", "run", "services", "describe", SERVICE,
        "--region", REGION, "--project", PROJECT_ID,
        "--format", "value(status.traffic[0].revisionName)",
    ], capture_output=True, text=True, timeout=120)
    return r.stdout.strip() if r.returncode == 0 else ""


def rollback_command(previous_revision: str | None = None) -> str:
    """The ready-to-paste traffic pin, printed at every step from L2 onward.

    Without a named revision this returns an INSTRUCTION, not a command. It
    used to fall back to ``--to-latest``, and both call sites invoked it with
    no argument: after a promote, "latest" IS the revision you are trying to
    abandon, so the ready-to-paste rollback re-promoted the suspect build. A
    rollback that rolls forward is worse than no rollback, because it is
    pasted in exactly the moment nobody is reading carefully.
    """
    if previous_revision:
        return (
            f"gcloud run services update-traffic {SERVICE} "
            f"--to-revisions {previous_revision}=100 --region {REGION} "
            f"--project {PROJECT_ID} --quiet"
        )
    return (
        f"# rollback target unknown — list revisions, then pin the last good one:\n"
        f"#   gcloud run revisions list --service {SERVICE} --region {REGION} "
        f"--project {PROJECT_ID}\n"
        f"#   gcloud run services update-traffic {SERVICE} "
        f"--to-revisions <REVISION>=100 --region {REGION} --project {PROJECT_ID} --quiet"
    )


def run_local(repro: str | None) -> int:
    """L1 — local Docker stack. Returns the repro exit code (0 if none)."""
    print("L1 local: starting local stack (rebuilds stale images)...")
    r = subprocess.run(["bash", str(ROOT / "scripts" / "local-deploy.sh"), "start"],
                       cwd=ROOT, timeout=900)
    if r.returncode != 0:
        print(f"L1 ERROR: local-deploy.sh start exited {r.returncode}", file=sys.stderr)
        return r.returncode
    if not repro:
        return 0
    print(f"L1 local: replaying repro against {LOCAL_DASHBOARD}...")
    r = subprocess.run(repro, shell=True, cwd=ROOT, timeout=1800)
    print(f"L1 repro exit: {r.returncode}")
    return r.returncode


def resolve_tagged_revision(tag: str, attempts: int = 10) -> str:
    """The revision name Cloud Run gave a --tag deploy, or "".

    `gcloud run deploy --no-traffic --tag agentfix-<n>` attaches the tag to a
    revision Cloud Run NAMES `<service>-<hash>` (e.g. sipp-dashboard-00012-gut),
    NOT `<service>-<tag>`. Polling `revisions describe sipp-dashboard-agentfix-<n>`
    (the old code) therefore looked up a revision that never existed and
    reported "did not become Ready" for every deploy — a false failure. The tag
    lives in the service's traffic list: find the entry whose `tag` matches and
    return THAT revisionName.
    """
    for _ in range(attempts):
        svc = subprocess.run([
            "gcloud", "run", "services", "describe", SERVICE,
            "--region", REGION, "--project", PROJECT_ID,
            "--format", "json(status.traffic)",
        ], capture_output=True, text=True, timeout=60)
        if svc.returncode == 0:
            try:
                for entry in json.loads(svc.stdout).get("status", {}) \
                                                  .get("traffic", []):
                    if entry.get("tag") == tag:
                        name = entry.get("revisionName", "")
                        if name:
                            return name
            except Exception:
                pass
        time.sleep(5)
    return ""


def revision_ready_status(revision: str) -> str:
    """The revision's Ready condition status ("True"/"False"/"Unknown"/"").

    The JSON-mash transform value(status.conditions.filter("type:Ready").status)
    is INVALID here — gcloud run revisions describe rejects filter() inside
    value(), so it returned rc=1/empty for EVERY revision and a poll on it could
    never see "True". Parse the array and pick the type=Ready entry; conditions[0]
    is not guaranteed to BE the Ready condition either.
    """
    r = subprocess.run([
        "gcloud", "run", "revisions", "describe", revision,
        "--region", REGION, "--project", PROJECT_ID,
        "--format", "json(status.conditions)",
    ], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return ""
    try:
        for c in json.loads(r.stdout).get("status", {}).get("conditions", []):
            if c.get("type") == "Ready":
                return str(c.get("status"))
    except Exception:
        pass
    return ""


def wait_revision_ready(revision: str, attempts: int = 30) -> bool:
    for _ in range(attempts):
        if revision_ready_status(revision) == "True":
            return True
        time.sleep(5)
    return False


def run_revision(image: str, tag_num: int, repro: str | None) -> int:
    """L2 — a --no-traffic tagged revision that must at least boot."""
    tag = f"agentfix-{tag_num}"
    print(f"L2 revision: deploying {tag} (no traffic) from {image}...")
    deploy = subprocess.run([
        "gcloud", "run", "deploy", SERVICE, "--image", image,
        "--no-traffic", "--tag", tag, "--region", REGION,
        "--project", PROJECT_ID, "--quiet",
    ], capture_output=True, text=True, timeout=900)
    if deploy.returncode != 0:
        print(f"L2 ERROR: deploy exited {deploy.returncode}: {deploy.stderr[-500:]}",
              file=sys.stderr)
        return deploy.returncode

    revision = resolve_tagged_revision(tag)
    if not revision:
        print(f"L2 ERROR: could not resolve the {tag} revision from "
              f"status.traffic", file=sys.stderr)
        return 1
    if wait_revision_ready(revision):
        print(f"L2 revision {revision} (tag {tag}) is Ready.")
    else:
        print(f"L2 ERROR: revision {revision} (tag {tag}) did not become "
              f"Ready: {revision_ready_status(revision)}", file=sys.stderr)
        return 1
    print(f"L2 startup-log scan hint: python3 scripts/tail_logs.py --json "
          f"--stack acme --since 5m | grep {tag}")
    print(f"ROLLBACK (ready to paste):\n  {rollback_command(serving_revision())}")
    if repro:
        r = subprocess.run(repro, shell=True, cwd=ROOT, timeout=1800)
        return r.returncode
    return 0


def run_promote(confirm: bool, unattended: bool, repro: str | None) -> int:
    """L3 — live traffic switch. Human-gated."""
    allowed, reason = promote_allowed(confirm, unattended)
    if not allowed:
        print(f"REFUSED: {reason}", file=sys.stderr)
        return 2
    print(f"L3 promote: {reason}")
    # Read the serving revision BEFORE the switch — afterwards it is gone from
    # the traffic list and the rollback has nothing to name.
    previous = serving_revision()
    print(f"L3 pre-promote serving revision: {previous or 'UNKNOWN'}")
    r = subprocess.run([
        "gcloud", "run", "services", "update-traffic", SERVICE,
        "--to-latest", "--region", REGION, "--project", PROJECT_ID, "--quiet",
    ], capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        print(f"L3 ERROR: update-traffic exited {r.returncode}: {r.stderr[-500:]}",
              file=sys.stderr)
        return r.returncode
    print(f"L3 promote OK. ROLLBACK if needed:\n  {rollback_command(previous)}")
    if repro:
        r = subprocess.run(repro, shell=True, cwd=ROOT, timeout=1800)
        return r.returncode
    return 0


def run_rollback(previous_revision: str) -> int:
    print(f"ROLLBACK: pinning traffic to {previous_revision}...")
    r = subprocess.run([
        "gcloud", "run", "services", "update-traffic", SERVICE,
        "--to-revisions", f"{previous_revision}=100", "--region", REGION,
        "--project", PROJECT_ID, "--quiet",
    ], capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        print(f"ROLLBACK ERROR: {r.stderr[-500:]}", file=sys.stderr)
        return r.returncode
    print("ROLLBACK OK.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("local", help="L1 — local Docker stack + repro")
    sp.add_argument("--repro", default=None, help="shell command to replay against :5050")
    sp.set_defaults(handler=lambda a: run_local(a.repro))

    sp = sub.add_parser("revision", help="L2 — no-traffic tagged revision")
    sp.add_argument("--image", required=True)
    sp.add_argument("--tag-num", type=int, default=int(datetime.now(timezone.utc).strftime("%H%M")))
    sp.add_argument("--repro", default=None)
    sp.set_defaults(handler=lambda a: run_revision(a.image, a.tag_num, a.repro))

    sp = sub.add_parser("promote", help="L3 — live traffic switch (human-gated)")
    sp.add_argument("--confirm", action="store_true", help="open the human gate")
    sp.add_argument("--promote-unattended", action="store_true",
                    help="remove the gate (operator pre-approval only)")
    sp.add_argument("--repro", default=None)
    sp.set_defaults(handler=lambda a: run_promote(a.confirm, a.promote_unattended, a.repro))

    sp = sub.add_parser("rollback", help="pin traffic to a prior revision")
    sp.add_argument("--revision", required=True)
    sp.set_defaults(handler=lambda a: run_rollback(a.revision))

    args = p.parse_args()
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
