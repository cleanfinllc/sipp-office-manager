# Documentation Index — start here (written for AI coding agents)

This file is the entry point for traversing the documentation tree of
**sipp-office-manager**, a multi-agent solar-asset-management platform
(Gemini-orchestrated agents, Flask dashboard, PostgreSQL ×5, deployable to
GCP / AWS / Azure or local Docker Compose).

## How to read this tree

1. **`../CLAUDE.md` is the authority.** It carries the hard rules and the
   accumulated failure-mode lore. Nothing below overrides it; the subsystem
   docs expand it with anchors. When a doc and CLAUDE.md disagree, CLAUDE.md
   wins and the doc has rotted — fix the doc.
2. **Anchors over trust.** Claims carry `file:line` or test-name anchors.
   Line numbers drift; the claim is the thing to re-verify, not to trust.
   Grep the symbol if the line moved.
3. **Config is three-tier** (`core/config_loader.py`): `config/local/*.json`
   (real tenant, gitignored) → `config/*.json` (CHANGE_ME templates) →
   empty+warning. **Never open a config path directly** and **never write
   tenant identity into tracked files** — CI (gitleaks +
   `tests/test_no_business_data_in_configs.py`) fails the build on real
   domains/emails/project ids. Docs use placeholders and config pointers.
4. **Tests are load-bearing documentation.** Guard tests pin invariants and
   each was proved to fail against the defect it guards. If you change a
   behavior a guard pins, you are either fixing the guard's subject or
   reintroducing a documented defect — check which.

## `docs/internal/` is not in the public repository

Paths under `docs/internal/` (`OPEN_WORK.md`, `DECISIONS.md`, `CHANGES.md`, the
agent prompt and handover files) are the maintainers' private working notes.
They are written from a real deployment's incidents and contracts, so they are
gitignored and never published. A reference to one in a comment or in
`CLAUDE.md` names where a maintainer can read the history; the rule it
explains is always stated where it is cited.

## Reading order by task

| If you need to understand… | Read, in order |
|---|---|
| The whole system, first contact | this file → [ARCHITECTURE.md](ARCHITECTURE.md) → `../CLAUDE.md` → [TECH_STACK.md](TECH_STACK.md) |
| The 25 agents, scheduling, run lifecycle | [AGENTS.md](AGENTS.md) → [AI_ORCHESTRATOR.md](AI_ORCHESTRATOR.md) |
| The AI orchestrator (action / analyst / AE-live), LLM usage rules | [AI_ORCHESTRATOR.md](AI_ORCHESTRATOR.md) |
| The web dashboard, auth (IAP/API-key/session), RBAC, run streaming | [DASHBOARD.md](DASHBOARD.md) |
| Mail (Gmail / Office365) — one backend per deployment | [MAIL_PROVIDERS.md](MAIL_PROVIDERS.md) |
| File storage (Google Drive / GCS / S3 / SharePoint-OneDrive) | [STORAGE_PROVIDERS.md](STORAGE_PROVIDERS.md) |
| Energy/monitoring data (AlsoEnergy/Enphase/Tesla, KPIs, BESS) | [ENERGY_DATA_LAYER.md](ENERGY_DATA_LAYER.md) |
| Deploying anywhere / cross-cloud parity | [MULTI_CLOUD.md](MULTI_CLOUD.md) → [DEPLOYMENT.md](DEPLOYMENT.md) |
| GCP specifically (production since 2026-08-14) | [DEPLOYMENT.md](DEPLOYMENT.md) §Cloud + [MULTI_CLOUD.md](MULTI_CLOUD.md) §IAP |
| Config keys and env vars | [CONFIGURATION.md](CONFIGURATION.md), [environment-variables.md](environment-variables.md) |
| First-time setup | [SETUP.md](SETUP.md), [gmail-service-account.md](gmail-service-account.md) |
| Why something is the way it is (dated owner decisions) | [DECISIONS.md](internal/DECISIONS.md) |
| What is known-unfinished and why | [OPEN_WORK.md](internal/OPEN_WORK.md) |
| DB migration/bootstrap history and rules | [CLOUD_SQL_MIGRATION_PLAN.md](internal/CLOUD_SQL_MIGRATION_PLAN.md) |

## System in one paragraph

`office_manager.py` (CLI) and `dashboard/app.py` (Flask, :5050) front a
Gemini-powered orchestrator (`core/llm_client.py`, `core/router.py`,
`core/supervisor.py`) that routes natural language to one of ~25 agents
(`modules/*`, catalog in [AGENTS.md](AGENTS.md)), answers data questions via
DuckDB text-to-SQL over five PostgreSQL databases (`core/data_analyst.py`),
or runs a LangGraph ReAct agent against a PowerTrack MCP server
(`core/ae_analyst.py`). Pluggable provider layers (`core/providers/`)
abstract mail (Gmail/Office365), file storage (Drive/GCS/S3/SharePoint),
secrets (GCP/AWS/env) and energy monitoring (AlsoEnergy/Enphase/Tesla).
Deployment is one CLI (`deploy.py`) over three Pulumi programs (`infra/`);
production is currently the GCP leg behind an IAP load balancer, with the
local Docker stack reduced to desktop-bound agents + disaster recovery.

## Topology at a glance

```mermaid
flowchart LR
  U[User / browser] -->|IAP| D[Dashboard Flask :5050\nCloud Run]
  CLI[office_manager.py] --> ORCH
  D --> ORCH[Orchestrator\nrouter + supervisor + Gemini]
  ORCH -->|action mode| AG[Agents modules/*\nCloud Run Jobs / local]
  ORCH -->|analyst mode| DA[DuckDB text-to-SQL]
  ORCH -->|AE live| AE[LangGraph ReAct\nPowerTrack MCP]
  AG --> P[(PostgreSQL ×5\nom/ar/ap/office_manager/finance)]
  DA --> P
  D --> P
  AG --> MAIL[MailProvider\nGmail | Office365]
  AG --> FS[FileStore\nDrive | GCS | S3 | SharePoint]
  AG --> MON[Monitoring\nAlsoEnergy | Enphase | Tesla]
  SCHED[Cloud Scheduler 24 triggers\nderived from office-config] --> AG
```

## Invariants every agent must know before editing code

Full statements + anchors live in `../CLAUDE.md`; headline list:

- Vendor emails are **drafts, never sends**; only the admin address gets a send.
- The curtailment tracker **never bills**; reserves arithmetic is code, not a
  prompt; covenant/terms extraction **proposes, never applies**.
- `--dry-run` returns before the write — a green dry run proves routing, not SQL.
- DDL runs as the owner role (`DB_DDL_USER`); non-owner DDL silently rolls back.
- A containerised failure may be **stale code** — check `/health` `.build.stale`
  before debugging.
- One mail backend per deployment (`tenant.json -> mail_provider`); ask the
  factory by **purpose**, never by provider name.
- Config-derived cloud job lists, never hand-maintained tables.
- A verify/guard that can report success while doing nothing is the repo's
  most common failure mode — every new guard test must be **proved to fail**
  against the defect it guards.

## Documents NOT in the main flow

`CHANGES.md` (chronological change log), `W10_PLAN.md`,
`CLINE_*`/`CLAUDE_REVIEW_PROMPT_*`/`CLAUDE_CODE_UPDATE_*` (workstream handovers,
review prompts and session updates — historical records of how each subsystem was
built and reviewed; useful as worked examples of the verification bar), `archive/` (superseded),
`design/`, `mockups/`, `OPENSOURCE_REMEDIATION_PLAN.md` (the sanitization
story), `sipp_*.md` / `new_features_2.md` (older specs).
