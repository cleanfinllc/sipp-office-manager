#!/usr/bin/env python3
"""Reconcile Gmail AR/AP routing: label tree, server-side filters, and the sweep.

Four independently-invocable jobs, because they have different cadences:

    --labels    ensure the AR label tree exists          (deploy-time, idempotent)
    --filters   converge the server-side filters          (deploy-time)
    --sweep     label what filters cannot reach           (SCHEDULED, monthly)
    --audit     print counts only, writes nothing         (any time)

    --all       labels + filters + sweep + audit
    --dry-run   show every intended write without making one

Why `--sweep` is not optional: Gmail filters never run on outbound mail and never
run retroactively. Roughly a third of the PPA-invoice corpus is invoices we
SENT, which no filter will ever touch, and a newly created filter labels nothing
that already exists. Run it monthly, shortly after the 1st when the invoice batch
lands.

The only destructive step is the filter delete-then-recreate (Gmail has no
filter-update API). `--dry-run` prints exactly which filters would go and which
would arrive; a wrong negatedQuery silently un-files mail rather than erroring,
so look at that output before the first real run.

    python3 scripts/gmail_intake.py --audit
    python3 scripts/gmail_intake.py --all --dry-run
    python3 scripts/gmail_intake.py --all
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from google.auth.exceptions import RefreshError  # noqa: E402
from googleapiclient.errors import HttpError  # noqa: E402

from core.gmail_intake import (  # noqa: E402
    ap_filter_specs, ar_filter_specs, ar_label_colors, ar_labels,
    assert_gmail_backend, audit_queries, chunked, filter_matches,
    internal_noise_query, leak_query, quote_label, resolve_label_ids,
    sweep_buckets, ap_labels,
)
from core.logging_config import configure_logging  # noqa: E402

configure_logging()

#: Printed verbatim when a filter write is refused. Measured, not guessed:
#: `mail.google.com` lists filters fine and cannot write them.
SCOPE_HELP = (
    "\n403 — this delegation cannot WRITE Gmail filters.\n"
    "  Reading them works (mail.google.com covers filters.list), so a successful\n"
    "  audit is not evidence the reconcile will run.\n"
    "  Fix: Workspace Admin -> Security -> Access and data control -> API controls\n"
    "  -> Manage Domain Wide Delegation -> edit the existing client and ADD:\n"
    "      https://www.googleapis.com/auth/gmail.settings.basic\n"
    "  Scopes are matched by exact string; keep the existing ones. See\n"
    "  docs/gmail-service-account.md.\n"
    "  The --sweep half needs no new scope and has already run."
)


MAIL_SCOPE = "https://mail.google.com/"
SETTINGS_SCOPE = "https://www.googleapis.com/auth/gmail.settings.basic"


def _service(*, settings: bool = False):
    """Gmail service via the tenant's own delegation — never a desktop OAuth flow.

    The reference spike ran an InstalledAppFlow because it had no repo access.
    Here `gmail_auth: service_account` means there are no token files at all.

    TWO services, on purpose. A delegated token carries exactly the scopes the
    assertion REQUESTS, and a scope the Workspace grant lacks fails the whole
    token, not just the call that needs it. Requesting the settings scope for
    everything would therefore make a missing filter permission break the sweep
    and the label writes too — work that needs no such permission.

    Scope facts, measured 2026-09-01 (read and write differ, and nothing
    documents that clearly):
      * `mail.google.com` CAN list filters.
      * It CANNOT create or delete them — 403 insufficientPermissions.
    So a successful `filters().list()` is not evidence the reconcile will run.
    """
    from core.google_delegation import build_gmail_service
    scopes = [MAIL_SCOPE] + ([SETTINGS_SCOPE] if settings else [])
    return build_gmail_service(scopes, "ap")


def _label_map(svc) -> dict[str, str]:
    res = svc.users().labels().list(userId="me").execute()
    return {lb["name"]: lb["id"] for lb in res.get("labels", [])}


def _search(svc, query: str) -> list[str]:
    """Every message id matching a query, paginated to exhaustion.

    `resultSizeEstimate` is approximate and must never be used as a stopping
    condition — that is how the AP backlog starved.
    """
    ids: list[str] = []
    token = None
    while True:
        res = svc.users().messages().list(
            userId="me", q=query, maxResults=500, pageToken=token).execute()
        ids += [m["id"] for m in res.get("messages", [])]
        token = res.get("nextPageToken")
        if not token:
            return ids


# ── Jobs ─────────────────────────────────────────────────────────────────────

def ensure_labels(svc, dry_run: bool) -> dict[str, str]:
    have = _label_map(svc)
    colors = ar_label_colors()
    for key, name in ar_labels().items():
        if name in have:
            continue
        bg, fg = colors.get(key, ["#16a765", "#ffffff"])
        print(f"  + label {name}")
        if dry_run:
            continue
        created = svc.users().labels().create(userId="me", body={
            "name": name,
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
            "color": {"backgroundColor": bg, "textColor": fg},
        }).execute()
        have[name] = created["id"]
    if not dry_run:
        have = _label_map(svc)
    return have


def reconcile_filters(svc, labels: dict[str, str], dry_run: bool) -> None:
    """Converge the AR and AP filters on the desired set.

    Keyed on criteria, never on filter ids: there is no update API, so every
    edit yields a new id and any stored id is stale the moment it is used.
    """
    existing = svc.users().settings().filters().list(
        userId="me").execute().get("filter", [])
    desired = ap_filter_specs() + ar_filter_specs()
    ap_parent = ap_labels()["parent"]
    ar_parent = ar_labels()["parent"]
    owned_ids = {labels.get(ap_parent), labels.get(ar_parent)}

    # CREATE FIRST, DELETE SECOND. Gmail has no filter-update API, so this is
    # unavoidably delete+create — and the order decides what a partial failure
    # leaves behind. Creating first can only ever produce a brief OVERLAP, which
    # is harmless: every matching filter runs and re-adding a label is a no-op.
    # Deleting first produces a GAP, and a gap means incoming bills arrive
    # unlabelled and are invisible to step1_fetch's work queue.
    for spec in desired:
        if any(filter_matches(f, spec, labels) for f in existing):
            print(f"  = {spec['name']} already present")
            continue
        print(f"  + {spec['name']}: {spec['criteria']}")
        if dry_run:
            continue
        action = {"addLabelIds": resolve_label_ids(labels, spec["add"])}
        if spec["remove"]:
            action["removeLabelIds"] = list(spec["remove"])
        svc.users().settings().filters().create(
            userId="me", body={"criteria": spec["criteria"], "action": action}).execute()

    # Now remove any filter that labels AR or AP but is not in the desired set.
    # This is what actually retires the over-broad AP filter.
    for f in existing:
        adds = set(f.get("action", {}).get("addLabelIds", []))
        if not adds & owned_ids:
            continue                      # someone else's filter — leave alone
        if any(filter_matches(f, d, labels) for d in desired):
            continue                      # already what we want
        print(f"  - delete stale: {f.get('criteria', {})}")
        if not dry_run:
            svc.users().settings().filters().delete(userId="me", id=f["id"]).execute()


def sweep(svc, labels: dict[str, str], dry_run: bool) -> None:
    """Label what the filters cannot reach, then clear what does not belong."""
    for query, names in sweep_buckets():
        # Only the ones missing the child label — the query is quoted because
        # label names carry '-' and '/'.
        todo = _search(svc, f"{query} -{quote_label(names[-1])}")
        print(f"  {len(todo):>5}  add {', '.join(names)}")
        if dry_run or not todo:
            continue
        add = resolve_label_ids(labels, names)
        for batch in chunked(todo):
            svc.users().messages().batchModify(
                userId="me", body={"ids": batch, "addLabelIds": add}).execute()

    ap_parent = ap_labels()["parent"]
    for what, query in (("AR mislabelled as AP", leak_query()),
                        ("platform mail in AP", internal_noise_query())):
        stuck = _search(svc, query)
        print(f"  {len(stuck):>5}  remove {ap_parent} from {what}")
        if dry_run or not stuck:
            continue
        for batch in chunked(stuck):
            svc.users().messages().batchModify(
                userId="me",
                body={"ids": batch, "removeLabelIds": [labels[ap_parent]]}).execute()


def audit(svc) -> int:
    """Print the acceptance counts. Returns non-zero if an invariant is broken."""
    counts = {name: len(_search(svc, q)) for name, q in audit_queries().items()}
    for name, n in counts.items():
        print(f"  {name:<30} {n:>6}")

    failures = [k for k in ("LEAK: AR still in AP", "GAP: AR with no AR label",
                            "NOISE: platform mail in AP") if counts.get(k, 0) != 0]
    split = counts.get("  invoices issued", 0) + counts.get("  customer replies", 0)
    if split != counts.get("AR total", -1):
        failures.append(f"AR split {split} != AR total {counts.get('AR total')}")
    if failures:
        print(f"\n  FAILED invariants: {failures}")
        return 1
    print("\n  all invariants hold")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--labels", action="store_true")
    ap.add_argument("--filters", action="store_true")
    ap.add_argument("--sweep", action="store_true")
    ap.add_argument("--audit", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not any([args.labels, args.filters, args.sweep, args.audit, args.all]):
        ap.print_help()
        return 1

    assert_gmail_backend()
    svc = _service()
    failures: list[str] = []
    rc = 0

    if args.labels or args.filters or args.sweep or args.all:
        print("labels:")
        labels = ensure_labels(svc, args.dry_run)

    if args.filters or args.all:
        print("filters:")
        try:
            reconcile_filters(_service(settings=True), labels, args.dry_run)
        except HttpError as e:
            if not (e.resp.status == 403 and "insufficient" in str(e).lower()):
                raise
            failures.append("filters (insufficient scope)")
            print(SCOPE_HELP, file=sys.stderr)
        except RefreshError as e:
            # The Workspace grant lacks the scope entirely, so the token itself
            # is refused. Same operator fix, different symptom — say so rather
            # than surfacing a raw unauthorized_client.
            if "unauthorized_client" not in str(e):
                raise
            failures.append("filters (scope not granted to the delegation)")
            print(SCOPE_HELP, file=sys.stderr)

    # The sweep is deliberately NOT skipped when the filter step failed: it uses
    # gmail.modify (which this delegation has) and fixes different mail. Blocking
    # it would hide work that can be done behind a permission we do not have.
    if args.sweep or args.all:
        print("sweep:")
        sweep(svc, labels, args.dry_run)

    if args.audit or args.all:
        print("audit:")
        rc = audit(svc)

    if failures:
        print(f"\n  INCOMPLETE: {', '.join(failures)}", file=sys.stderr)
        return 2
    # A dry run reports intent; its audit reflects the CURRENT state, so a
    # pre-change invariant failure must not read as a failed run.
    return 0 if args.dry_run else rc


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    sys.exit(main())
