"""Allocate a QBO payment to projects by the AP invoices it paid.

QBO is the cash record of every O&M cost (see fetch-qbo-costs.py). Its project
split comes from each payment line's Class; a payment with no project Class —
and every payment to a configured insurer — used to be spread across all SPVs
by kW. That is wrong for a vendor who bills each project separately: an
insurance broker's per-LLC premium invoices, paid in cash, were going to land
on every project in proportion to its size instead of on the project each
invoice names.

The AP pipeline already holds those invoices with the project each is billed
to (``ap_db.invoices.billed_to_llc``, read off the document). When a payment's
amount is EXACTLY the sum of some of that vendor's unconsumed AP invoices, the
payment is allocated the way those invoices say. Anything else (no match, an
amount that matches nothing, AP unreachable) keeps the old rule, so this can
only replace a guess with a document, never invent a split.

ap_db and om_db are separate databases: the invoices are read once on the AP
connection and matched here in memory.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import combinations
from typing import Callable

#: Mirrors modules/ap-checker/scripts/_common.ACCEPTED_STATUSES (an invoice a
#: person accepted as a real bill); pinned equal by a unit test.
AP_ACCEPTED_STATUSES = ("parsed", "pending_approval", "approved", "filed", "paid", "unrouted")

#: An invoice may be paid up to this long after its date, and a payment is
#: never matched to an invoice dated more than a week after it.
MAX_AGE_DAYS = 400
LEAD_DAYS = 7
#: Bound on the exact-subset search (combinations examined per payment).
MAX_COMBINATIONS = 200_000
TOLERANCE = 0.005


def _day(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


@dataclass
class ApInvoice:
    id: int
    vendor_name: str
    amount: float
    project: str
    invoice_date: date | None


@dataclass
class ApAllocator:
    """Matches payments to AP invoices; each invoice is used at most once."""

    invoices: list[ApInvoice]
    same_vendor: Callable[[str, str], bool]
    used: set[int] = field(default_factory=set)
    matched: list[tuple[str, str, float, list[int]]] = field(default_factory=list)

    def allocate(self, vendor_name: str, total: float, txn_date) -> list[tuple[str, float, list[int]]] | None:
        """[(project, amount, [ap invoice ids])] summing to `total`, or None."""
        if not vendor_name or total is None or total <= 0:
            return None
        paid_on = _day(txn_date)
        cands = [inv for inv in self.invoices
                 if inv.id not in self.used and self.same_vendor(vendor_name, inv.vendor_name)
                 and _in_window(inv.invoice_date, paid_on)]
        if not cands:
            return None
        cands.sort(key=lambda i: (i.invoice_date or date.min, i.id))
        chosen = _exact_subset(cands, total)
        if chosen is None:
            return None
        self.used.update(i.id for i in chosen)
        by_project: dict[str, tuple[float, list[int]]] = {}
        for inv in chosen:
            amt, ids = by_project.get(inv.project, (0.0, []))
            by_project[inv.project] = (amt + inv.amount, ids + [inv.id])
        out = [(p, round(a, 2), ids) for p, (a, ids) in sorted(by_project.items())]
        # The split must add up to the cash paid, to the cent.
        drift = round(total - sum(a for _p, a, _i in out), 2)
        if drift:
            p, a, ids = out[-1]
            out[-1] = (p, round(a + drift, 2), ids)
        self.matched.append((vendor_name, str(txn_date), round(total, 2),
                             sorted(i.id for i in chosen)))
        return out


def _in_window(invoice_day: date | None, paid_on: date | None) -> bool:
    if invoice_day is None or paid_on is None:
        return True                     # an unknown date rules nothing out
    return paid_on - timedelta(days=MAX_AGE_DAYS) <= invoice_day <= paid_on + timedelta(days=LEAD_DAYS)


def _exact_subset(cands: list[ApInvoice], total: float) -> list[ApInvoice] | None:
    """The invoices whose amounts sum to `total`: a single invoice first, then
    every candidate, then the smallest subsets (earliest-dated first)."""
    for inv in cands:
        if abs(inv.amount - total) < TOLERANCE:
            return [inv]
    if abs(sum(i.amount for i in cands) - total) < TOLERANCE:
        return list(cands)
    examined = 0
    for size in range(2, min(len(cands), 12)):
        for combo in combinations(cands, size):
            examined += 1
            if examined > MAX_COMBINATIONS:
                return None
            if abs(sum(i.amount for i in combo) - total) < TOLERANCE:
                return list(combo)
    return None


def load_ap_invoices(ap_conn, resolve_project: Callable[[str], str | None]) -> tuple[list[ApInvoice], int]:
    """Accepted AP invoices with a positive amount and a resolvable project.

    Returns (invoices, skipped) — skipped counts rows whose billed-to name does
    not resolve to a known project (they cannot say where the cost goes).
    """
    marks = ", ".join("?" for _ in AP_ACCEPTED_STATUSES)
    rows = ap_conn.execute(
        "SELECT id, vendor_name, amount_due, billed_to_llc, invoice_date FROM invoices "
        f"WHERE status IN ({marks}) AND amount_due > 0 "
        "AND vendor_name IS NOT NULL AND billed_to_llc IS NOT NULL",
        AP_ACCEPTED_STATUSES,
    ).fetchall()
    out, skipped = [], 0
    for r in rows:
        project = resolve_project(r["billed_to_llc"])
        if not project:
            skipped += 1
            continue
        out.append(ApInvoice(id=int(r["id"]), vendor_name=r["vendor_name"],
                             amount=round(float(r["amount_due"]), 2), project=project,
                             invoice_date=_day(r["invoice_date"])))
    return out, skipped


def build_allocator(resolve_project: Callable[[str], str | None], same_vendor,
                    get_connection=None) -> tuple[ApAllocator | None, str]:
    """(allocator, note). None with a reason when AP cannot be read — the
    caller then allocates exactly as before."""
    if get_connection is None:
        from db.connection import get_connection
    try:
        with get_connection("ap") as ap_conn:
            invoices, skipped = load_ap_invoices(ap_conn, resolve_project)
    except Exception as exc:                       # AP is a refinement, never a blocker
        return None, f"AP invoices unavailable ({type(exc).__name__}: {exc}); kW rule kept"
    note = f"{len(invoices)} AP invoice(s) available for project allocation"
    if skipped:
        note += f" ({skipped} skipped: billed-to name is not a known project)"
    return ApAllocator(invoices, same_vendor), note
