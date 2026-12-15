"""Reserve requirement and allocation engine — declarative, deterministic.

A reserve spec answers three questions, each of them a named rule rather than
tenant-specific code:

  requirement  How much must be held?      months_of_rent | fixed | dscr_multiple
  deductions   What is already spoken for? a list of named liabilities
  allocation   How is the rest split?      pro_rata (by a basis) | equal | by_target

Why this is config and not an LLM prompt
----------------------------------------
The arithmetic here feeds lender covenant reporting: it must be reproducible a
year from now, inspectable line by line, and identical on every run. A prompt is
none of those. The variability between tenants is in the *parameters* — months
of rent vs a DSCR multiple, which liabilities net out, what basis to allocate on
— which a schema expresses exactly and a prompt only approximates. An LLM earns
its place *authoring* a spec from a loan agreement for a human to approve, never
evaluating one at run time.

The Acme case this was built from
--------------------------------
Maplewood Ave Solar LLC holds one pooled account covering several leases.
Part of that balance is already committed, and only the remainder is reserve. The
requirement is three months of rent per lease; the available cash is allocated
across leases in proportion to project size.

Two defects this replaces. ``reserve_accounts.target_balance`` was maintained by
hand, and ``run_reserve_manager.py`` compared the whole account balance against
each individual lease target — so a set of leases needing $188,400 in aggregate
each passed against a single balance, and a pooled-account shortfall could not
be detected at all.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Callable

from core.finance.leaseback import rent_for_date

# ── Requirement rules ────────────────────────────────────────────────────────
# Each returns {component_name: required_amount}. Components are whatever the
# reserve is measured per — a lease, a debt instrument, the entity as a whole.

def _req_months_of_rent(spec: dict, ctx: dict) -> dict[str, float]:
    """N months of contractual rent, one component per lease."""
    months = float(spec.get("months", 0))
    if months <= 0:
        raise ValueError("months_of_rent requires a positive 'months'")
    leases = ctx.get("leases") or []
    if not leases:
        raise ValueError("months_of_rent requires leases in the context")
    # Q1: the requirement follows the rent CURRENTLY due (rent_for_date), not
    # the step-1 rent, so a lease whose rent has stepped up requires more.
    # ``rent_basis: "step1"`` restores the old base_rent_monthly behaviour.
    basis = (spec.get("rent_basis") or "current").lower()
    if basis not in ("current", "step1"):
        raise ValueError(f"rent_basis must be 'current' or 'step1', got {basis!r}")
    as_of = ctx.get("as_of") or date.today()
    out = {}
    for lease in leases:
        rent = (rent_for_date(lease, as_of) if basis == "current"
                else lease.get("base_rent_monthly"))
        if rent is None:
            raise ValueError(f"no rent figure for lease {_component_name(lease)!r}")
        out[_component_name(lease)] = round(months * float(rent), 2)
    return out


def _req_fixed(spec: dict, ctx: dict) -> dict[str, float]:
    """Explicit amounts, keyed by component name."""
    amounts = spec.get("amounts") or {}
    if not amounts:
        raise ValueError("fixed requires a non-empty 'amounts' map")
    return {k: round(float(v), 2) for k, v in amounts.items()}


def _req_dscr_multiple(spec: dict, ctx: dict) -> dict[str, float]:
    """N times periodic debt service, one component per instrument."""
    multiple = float(spec.get("multiple", 0))
    if multiple <= 0:
        raise ValueError("dscr_multiple requires a positive 'multiple'")
    service = ctx.get("debt_service") or {}
    if not service:
        raise ValueError("dscr_multiple requires debt_service in the context")
    return {k: round(multiple * float(v), 2) for k, v in service.items()}


REQUIREMENT_RULES: dict[str, Callable[[dict, dict], dict[str, float]]] = {
    "months_of_rent": _req_months_of_rent,
    "fixed": _req_fixed,
    "dscr_multiple": _req_dscr_multiple,
}


# ── Allocation methods ───────────────────────────────────────────────────────
# Each returns {component_name: share}, shares summing to 1.0.

def _alloc_pro_rata(spec: dict, requirements: dict[str, float], ctx: dict) -> dict[str, float]:
    """Proportional to a numeric basis field on each component."""
    basis = spec.get("basis")
    if not basis:
        raise ValueError("pro_rata requires a 'basis' field name")
    weights = ctx.get("basis_values") or {}
    missing = [k for k in requirements if k not in weights]
    if missing:
        raise ValueError(f"pro_rata basis {basis!r} missing for: {sorted(missing)}")
    total = sum(float(weights[k]) for k in requirements)
    if total <= 0:
        raise ValueError(f"pro_rata basis {basis!r} sums to zero")
    return {k: float(weights[k]) / total for k in requirements}


def _alloc_equal(spec: dict, requirements: dict[str, float], ctx: dict) -> dict[str, float]:
    n = len(requirements)
    if not n:
        return {}
    return {k: 1.0 / n for k in requirements}


def _alloc_by_target(spec: dict, requirements: dict[str, float], ctx: dict) -> dict[str, float]:
    """Proportional to each component's own requirement."""
    total = sum(requirements.values())
    if total <= 0:
        raise ValueError("by_target allocation needs a positive total requirement")
    return {k: v / total for k, v in requirements.items()}


ALLOCATION_METHODS: dict[str, Callable[[dict, dict, dict], dict[str, float]]] = {
    "pro_rata": _alloc_pro_rata,
    "equal": _alloc_equal,
    "by_target": _alloc_by_target,
}


def _component_name(lease: dict) -> str:
    """Stable component key for a lease — the site label's trailing segment.

    site_label is inconsistently spelled across the tenant file ("Mapelwood" vs
    "Maplewood" on 6 leases each), so only the part after the separator is used.
    """
    label = str(lease.get("site_label") or lease.get("id") or "")
    return label.split(" - ")[-1].strip()


# ── Evaluation ───────────────────────────────────────────────────────────────

def evaluate(spec: dict, balance: float | None, ctx: dict) -> dict[str, Any]:
    """Evaluate one reserve spec. Pure arithmetic — no I/O, no network.

    Args:
        spec:    one entry from reserves.json
        balance: the account balance, or None when it could not be read
        ctx:     {"leases": [...], "basis_values": {component: number}, ...}

    Returns a dict carrying the requirement, the deductions, the available cash
    and the per-component allocation, plus an aggregate funded/shortfall view.

    ``shortfall`` is computed on the AGGREGATE (total requirement vs available
    cash), which is the only meaningful test for a pooled account. Per-component
    numbers are an allocation of what is actually there, not a set of independent
    pass/fail tests against the same balance.
    """
    req_spec = spec.get("requirement") or {}
    rule = REQUIREMENT_RULES.get(req_spec.get("type"))
    if rule is None:
        raise ValueError(
            f"unknown requirement type {req_spec.get('type')!r}; "
            f"known: {sorted(REQUIREMENT_RULES)}"
        )
    requirements = rule(req_spec, ctx)
    total_required = round(sum(requirements.values()), 2)

    deductions = [
        {"name": d.get("name", "unnamed"),
         "amount": round(float(d.get("amount", 0)), 2),
         "as_of": d.get("as_of")}
        for d in (spec.get("deductions") or [])
    ]
    total_deductions = round(sum(d["amount"] for d in deductions), 2)

    alloc_spec = spec.get("allocation") or {"method": "by_target"}
    method = ALLOCATION_METHODS.get(alloc_spec.get("method"))
    if method is None:
        raise ValueError(
            f"unknown allocation method {alloc_spec.get('method')!r}; "
            f"known: {sorted(ALLOCATION_METHODS)}"
        )
    shares = method(alloc_spec, requirements, ctx)

    result: dict[str, Any] = {
        "project_co": spec.get("project_co"),
        "requirement_type": req_spec.get("type"),
        "allocation_method": alloc_spec.get("method"),
        "components": {},
        "total_required": total_required,
        "deductions": deductions,
        "total_deductions": total_deductions,
        "balance": None if balance is None else round(float(balance), 2),
        "available": None,
        "total_shortfall": None,
        "funded_pct": None,
        "balance_needed": round(total_required + total_deductions, 2),
    }

    if balance is None:
        # No reading — allocate nothing rather than invent a number. A reserve
        # whose balance could not be read is unknown, not fully funded.
        result["components"] = {
            k: {"required": requirements[k], "share": round(shares.get(k, 0), 6),
                "allocated": None, "shortfall": None}
            for k in requirements
        }
        return result

    available = round(float(balance) - total_deductions, 2)
    result["available"] = available
    result["total_shortfall"] = round(max(0.0, total_required - available), 2)
    result["funded_pct"] = (round(available / total_required * 100, 2)
                            if total_required > 0 else None)

    allocatable = max(0.0, available)
    for k, required in requirements.items():
        share = shares.get(k, 0.0)
        allocated = round(allocatable * share, 2)
        result["components"][k] = {
            "required": required,
            "share": round(share, 6),
            "allocated": allocated,
            "shortfall": round(max(0.0, required - allocated), 2),
        }
    return result


def build_context(spec: dict, leases: list[dict],
                  as_of: date | None = None) -> dict[str, Any]:
    """Assemble the evaluation context for a spec from the leases config."""
    project_co = spec.get("project_co")
    mine = [x for x in leases if x.get("project_co") == project_co]
    basis = ((spec.get("allocation") or {}).get("basis")) or "sale_price"
    return {
        "leases": mine,
        "as_of": as_of or date.today(),
        "basis_values": {
            _component_name(x): float(x.get(basis) or 0)
            for x in mine if x.get(basis) is not None
        },
    }
