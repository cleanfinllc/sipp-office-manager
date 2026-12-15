# SIPP — First-Pass Design Set (Full Suite Solar & Storage)

Implementation-ready module specs. **Authoritative roadmap: [`../new_features_2.md`](../new_features_2.md) (v2).**
These pillar files are the detailed spec for v2, kept as a **superset**: every v2 module plus the additional
modules from the original design set, the latter flagged ***(superset — deferred, not in v2 core)***.
Read [`00-conventions.md`](00-conventions.md) first — DB topology (incl. the new 5th DB `finance_db`), how
agents/tables/tabs/roles/config are added, NFRs, and the module spec template.

| # | File | Pillar | Modules (★ = superset/deferred) |
|---|---|---|---|
| 00 | [conventions](00-conventions.md) | — | Shared patterns, DB topology, RBAC, NFRs, spec template |
| 01 | [storage-bess](01-storage-bess.md) | **B. Storage & BESS** (net-new) | B1 registry/monitoring · B2 EMS/market-sync · B3 sizing · B4 capacity/warranty |
| 02 | [finance-dscr](02-finance-dscr.md) | **F. Capital, Debt, Tax Equity & Lease** (net-new) | F1 debt · F2 tax-equity flip · F3 sale-leaseback · F4 DSCR/IRR/covenant · F5 reserves · F6 lender packager |
| 03 | [ppa-billing](03-ppa-billing.md) | **D. PPA Billing & Revenue** | D1 rate engine · D2 curtailment · D3 meter true-up |
| 04 | [ap-ar-accounting](04-ap-ar-accounting.md) | **E. AP/AR & Accounting** | E1 budget/allocation · E2 PO match + payment · E3 timesheets ★ |
| 05 | [om-field](05-om-field.md) | **C. O&M Dispatch & Field** | C1 SLA · C2 crews/skills · C3 spares/warranty · C4 PM · C5 mobile PWA ★ |
| 06 | [monitoring](06-monitoring.md) | **A. Monitoring Breadth** | A1 multi-OEM · A2 PR/yield-gap · A3 correlation filter · A4 weather fusion ★ · A5 digital twin ★ |
| 07 | [cross-cutting](07-cross-cutting.md) | **G. Cross-Cutting** | G1 contracts · G2 REC/ITC · G3 claims ★ · G4 drone import ★ · G5 investor portal ★ |

## Build order (Stage 0 foundation → 5 waves; from `new_features_2.md` §10 + the finance_db foundation)

- **Stage 0 — Foundation:** `finance_db` wiring (alias map, DuckDB attach, migrations tree, grants,
  provisioning, proxy — see [00 §1](00-conventions.md)); new RBAC roles (`field_tech`, `investor`);
  `core/providers/monitoring/` ABC scaffold; new config files + `examples/`.
- **Wave 1 — Storage + Capital Finance:** B1, B3, F1, F2, F3, F4, F5, F6.
- **Wave 2 — Revenue & Billing:** D1, D2, D3, E1, G1.
- **Wave 3 — Storage economics + O&M field:** B2, B4, C1, C2, C3, C4.
- **Wave 4 — Monitoring breadth:** A1, A2, A3 (+ A4★, A5★ as capacity allows).
- **Wave 5 — Accounting + cross-cutting:** E2, G2 (+ E3★, G3★, G4★, G5★ as capacity allows).

> Status: **first-pass design** — DDL, endpoints, and step scripts are implementation-ready, but effort tags
> are first-order; Wave 1 modules (DSCR engine F4, tax-equity flip F2, EMS B2) need bottom-up sizing.
> The autonomous build (branch `dev2`) is driven by [`../cline/cline-task-fullsuite-v2.md`](../cline/cline-task-fullsuite-v2.md).
