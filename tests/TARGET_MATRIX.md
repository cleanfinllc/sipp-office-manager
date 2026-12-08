# Dual-Target Test Matrix

Every test **file** (or class, where a file mixes buckets) under `tests/`,
classified by what it touches and where it may run. This is a **living document:
when you add a test, update its row here.** It exists to keep the cloud target
read-only-by-construction and prevent a suite "fits in bucket C" from silently
becoming a production writer.

The cloud target always means `SIPP_TEST_TARGET=cloud` against the default
deployment (stack `acme`, `https://sipp-dashboard.<tenant-domain>`, the production
Cloud SQL instance). Local is the zero-flag default.

## Buckets

| Bucket | Meaning | Cloud-target status |
|--------|---------|---------------------|
| **A** | Pure logic, no I/O (no live DB / dashboard / network). `tests/unit/*` is provably this (`_no_db_host` autouse fixture). | Runs identically under local and cloud; nothing target-dependent. |
| **B** | Read-only against a live DB / dashboard / external API. | **Dual-target** — runs for real under cloud (read-only). |
| **C** | Writes, but disciplined (insert-only-what-you-inserted, then delete). | Runs under cloud **only** behind `assert_writes_allowed()` — i.e. `SIPP_TEST_TARGET=cloud` **AND** `--allow-cloud-writes`. |
| **D** | Writes with no cleanup discipline, or writes a **financially load-bearing** table (`ppa_invoices`, `bank_deposits`, `debt_instruments`, `ar_matches`, terms-ingestion writers, AP/AR pipelines). | **Local-only permanently**, via `financial_writes_local_only()` — skipped under cloud even with `--allow-cloud-writes`. |
| **N/A** | Hits an external service (Gmail / Graph / Plaid / PowerTrack) or a separate concern (local Playwright walkthrough). | Target-orthogonal — running under cloud changes nothing it exercises. |
| **Cloud-only** | Tests a deployed Cloud Run service / real job execution with no local equivalent. | Already cloud-targeted by design (`test_cloud_deploy.py`). |

## Matrix

| Suite | Bucket | touches DB | touches dash HTTP | Cloud-target status | Reason |
|-------|--------|-----------|-------------------|---------------------|--------|
| `tests/unit/` (all) | A | no (autouse `_no_db_host`) | no | **runs** | Pure logic; no dual-target work needed — do not "fix". |
| `tests/compliance/` | A (most) | no live DB | no | **runs** | Static-analysis / config checks; `config_loader` reads are target-independent. Verify per-file. |
| `tests/test_api_endpoints.py` | B (one C sub-group) | no (HTTP only; the admin-user SEED is a bucket-C write and is skipped under cloud) | yes | **dual-target** | Thin over `tests/dashboard_checks.py`; `api_client()` (X-API-Key local / IAP cloud). `test_admin_users` seed is local-only (§9: no per-table sign-off). |
| `tests/test_cloud_deploy.py::TestAPIEndpoints` | B / Cloud-only | no | yes | **runs (cloud)** | Under `SIPP_TEST_TARGET=cloud` the whole file RUNS (the env var is the named target — G2); on a local-profile machine without the env var it skips with the deploy-profile reason. IAP auth; read-only. |
| `tests/test_cloud_deploy.py::TestDashboardGUI` | Cloud-only | no | yes (Playwright) | **runs (cloud)** | Inherently a deployed Cloud Run service; no local GUI equivalent. Chromium must be installed. |
| `tests/test_cloud_deploy.py::TestCloudInfra` | B / Cloud-only | no | no (gcloud) | **runs (cloud)** | gcloud describe/list, read-only. |
| `tests/test_cloud_deploy.py::TestAgentExecution` | Cloud-only | no | no | **runs (cloud)** | Executes a real Cloud Run job (dry-run-flagged); no local equivalent. |
| `tests/integration/` (all) | C (D where noted) | yes | yes | **skip-under-cloud** | `_dual_target_write_gate` + `assert_writes_allowed()`; writes dashboard tables. |
| `tests/integration/test_terms_ingestion_api.py` | D | yes (finance.debt_instruments) | yes | **skip-under-cloud** | Financial table; also `financial_writes_local_only()`. |
| `tests/integration/test_api_v2.py` | D | yes (finance.debt_instruments) | yes | **skip-under-cloud** | Financial table; also `financial_writes_local_only()`. |
| `tests/test_orchestrator.py` (unit classes) | A | no | no | **runs** | Mocked Gemini + DB. |
| `tests/test_orchestrator.py::TestRealDBQueries` | C | yes (site_registry) | no | **gate: --allow-cloud-writes** | `tenant_entities` seeds/cleans site_registry; `assert_writes_allowed()` gate added. |
| `tests/test_meter_trueup_fetch.py` | D | yes (ppa_invoices/meter_trueup/site_registry) | no | **skip-under-cloud** | `financial_writes_local_only()` added. |
| `tests/test_expected_vs_actual_offset.py` | D | yes (ppa_invoices/performance_kpi_daily) | no | **skip-under-cloud** | `financial_writes_local_only()` added. |
| `tests/test_cloud_prod_tripwire.py` | B (read-only guard) | yes (count(*) only) | no | **arms under cloud** | Row-count before/after guard on `site_registry`/`dashboard_users`/`runs`; read-only. |
| `tests/live/` (gmail_live, graph_mail_live, graph_live) | N/A | no | no | **target-orthogonal** | Hit Gmail/Graph directly, not the local-vs-cloud dashboard. |
| `tests/test_plaid_config.py` | N/A | no | no | **target-orthogonal** | Plaid API; read-only. |
| `tests/test_db_mcp_e2e.py` | N/A | yes | no | **target-orthogonal** | Cloud SQL proxy + DB shapes / schema; not dashboard-targeted. |
| `tests/puppeteer/test-all.js` | N/A | no | yes | **target-orthogonal** | Local GUI walkthrough, untouched by this plan. |
| `tests/e2e/` | B (gated) | no | yes (Playwright) | **gate: --allow-cloud-browser** | D3-approved for cloud (its own S3 stress-run session): `conftest.py` resolves the cloud dashboard URL and injects an IAP bearer header. Corrected 2026-08-22 — this row previously said "target-orthogonal... untouched by this plan," which went stale the moment `conftest.py` was made cloud-aware in this same PR (commit `165b5e9`) with no code-level guard; a bare `SIPP_TEST_TARGET=cloud pytest tests/ -q` would have silently swept it in. `assert_cloud_browser_allowed()` now requires the explicit flag, same "default to not" posture as bucket-C writes. |
| `tests/test_dashboard_ui.py` | N/A | no (HTTP only) | yes | **skip-under-cloud** | Added 2026-08-22 — missing from this matrix was itself a defect (found via the S1 stress run: 7 setup errors, "Dashboard did not start within 20 s"). Starts a LOCAL dashboard subprocess with no cloud equivalent; `pytestmark` now skips unconditionally under `current_target() == "cloud"`, same pattern as `financial_writes_local_only()`. |
## Guardrails baked in

- **The default stays local with zero flags.** A bare `pytest tests/` behaves
  exactly as before (`tests/conftest.py` only loads `.env.local.test` when
  `SIPP_TEST_TARGET` is `local`/unset).
- **`--allow-cloud-writes` requires BOTH the env var and the flag** — never
  either alone (`tests/target.assert_writes_allowed`).
- **Bucket D is local-only even with the flag** (`financial_writes_local_only`).
- **The tripwire** (`tests/test_cloud_prod_tripwire.py`) fails a cloud run that
  changes `site_registry`/`dashboard_users`/`runs` row counts between session
  start and end.

### Reproducible cloud-target run (G6, verified 2026-08-22)

The suites that are *target-meaningful* (bucket A/B + the cloud-only deploy
suite + the bucket-C/D gates) run under one switch. Orthogonal suites
(`tests/live`, `tests/autonomous`, puppeteer) are deliberately excluded — they
gate on `DASHBOARD_URL`/service capabilities, not the target, and would be
false failures in a target run. `tests/e2e` is excluded from this list too,
but for a different reason (corrected 2026-08-22): it's cloud-capable, not
target-orthogonal, and is now gated by `--allow-cloud-browser` — omitting the
flag here means it skips cleanly rather than running by accident; run it
deliberately as its own session (below), matching the S1–S6 stress-run plan
where browser E2E is its own stage (S3).

```bash
# Full target-meaningful cloud run (read-only; bucket C/D skip with named reasons,
# the tripwire guards the run). NOTE: the deploy suite is intentionally NOT in
# this session — TestAgentExecution executes real Cloud Run jobs, which creates
# `runs` rows by design; the tripwire (`runs` is one of its guards) would
# false-fail if the two ran in one session. Run them separately (next block).
SIPP_TEST_TARGET=cloud python3 -m pytest \
  tests/unit tests/compliance \
  tests/test_api_endpoints.py \
  tests/test_orchestrator.py tests/test_orchestrator_routing.py \
  tests/test_cloud_prod_tripwire.py \
  -q

# Standalone API-endpoint script against the same target (NOT pytest — a plain
# script; admin/delete/dismiss/retry/execute groups are skipped under cloud).
SIPP_TEST_TARGET=cloud python3 tests/test_api_endpoints.py

# Cloud-deploy suite — its own session (executes real Cloud Run jobs; runs are
# legitimately created here, so keep it separate from the tripwire session).
SIPP_TEST_TARGET=cloud python3 -m pytest tests/test_cloud_deploy.py -q

# Browser E2E — its own session (D3-approved; needs the explicit browser gate
# on top of the target switch, or it skips cleanly instead of running).
SIPP_TEST_TARGET=cloud python3 -m pytest tests/e2e -q --allow-cloud-browser

# Long-running forms (exceed interactive/tooling command caps): use the harness.
# The harness auto-wires --progress-file=<log>.progress — one line per terminal
# test outcome, flushed live — so a watcher reads a tiny file instead of the log.
#
#     SIPP_TEST_TARGET=cloud tests/run-target-suite.sh <pytest args> -q
#     tail -f /tmp/sipp-target-suite.<latest>.log.progress   # live progress
#     tail -1 /tmp/sipp-target-suite.<latest>.log.progress   # summary = verdict
SIPP_TEST_TARGET=cloud tests/run-target-suite.sh <same pytest args as above>
```

Everything is read-only by construction: any suite that would write skips
under cloud (bucket C needs `--allow-cloud-writes`, bucket D is local-only),
and the tripwire fails the session if a monitored production row count moved.

## Open decisions (flagged to a human, not decided here — §9)

- Whether bucket C should ever really target production Cloud SQL, or whether a
  separate non-prod Cloud SQL DB/schema should be provisioned for write testing
  (`infra/gcp/__main__.py` — out of this plan's testing-only scope).
- **Which** bucket-C tables, if any, get per-table sign-off. Default posture:
  **none are pre-approved**; the flag existing is not an agreement to use it.
- Whether this matrix should be CI-enforced (a test failing when a new `test_*.py`
  has no row) — worth proposing, not silently deciding.