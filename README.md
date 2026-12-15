# sipp-office-manager

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

*An AI agent by CleanFin LLC.*

AI-powered office automation platform for solar and renewable energy asset managers.
A Gemini-powered orchestrator that supervises 25 specialized agents — AR reconciliation,
AP invoice intake, O&M dispatch (daily + weekly + thread monitoring), PPA invoicing,
cash management, bank statement downloads, PDF renaming, entity calendar tracking,
BESS monitoring, DSCR/covenant tracking, tax equity, sale-leaseback, contract ledger,
REC tracking, curtailment detection, meter true-up, and market price feeds — with a
DuckDB analytics layer for live cross-database queries.

Deployable on **GCP, AWS or Azure** — all three legs live-verified — for any solar
company via Pulumi IaC and a single Python CLI. Configurable LLM provider (Gemini
default, or OpenAI / Anthropic / Bedrock via LiteLLM), mail backend (Gmail or
Office365), and file storage (Google Drive, GCS, S3, SharePoint/OneDrive).

> **AI coding agents: start at [docs/README.md](docs/README.md)** — the
> navigation index for the architecture documentation tree (agents catalog,
> orchestrator, dashboard, mail/storage/energy provider layers, multi-cloud
> deployment), with reading order, invariants, and anchor conventions.
> The repository's hard rules live in [CLAUDE.md](CLAUDE.md).

---

## Quick Start

### 1. Clone and Configure

```bash
git clone https://github.com/cleanfinllc/sipp-office-manager.git
cd sipp-office-manager

# Copy the env template and fill in your API key
cp .env.local.example .env.local
# Edit .env.local: set GEMINI_API_KEY (get free at aistudio.google.com)
```

### 2. Configure Your Organization

All config files in `config/` contain `CHANGE_ME` placeholders. To set up for your company:

```bash
# Create local config directory (gitignored — your data stays private)
mkdir -p config/local

# Copy and edit the key configs
cp config/company-profile.json config/local/
cp config/tenant.json config/local/
cp config/entities.json config/local/

# Edit config/local/company-profile.json with your company name, email, branding
# Edit config/local/tenant.json with your GCP project ID, domain, Drive folder
# Edit config/local/entities.json with your LLC/SPV details
```

The `config_loader.py` automatically prefers `config/local/` over the tracked templates.

### 3. Run Locally (Docker)

```bash
docker compose up -d --build

# Verify
curl http://127.0.0.1:5050/health
# → {"db":"postgres","status":"ok"}
```

Dashboard: http://localhost:5050

### 4. Run Tests

```bash
# Config validation (ensures no secrets in tracked files)
python3 -m pytest tests/test_no_business_data_in_configs.py -v

# Integration + compliance tests
python3 -m pytest tests/integration/ tests/compliance/ tests/unit/ -v
```

---

## Architecture

```
  User / Browser
       │
       ▼
  Flask Dashboard  ←──── Scheduler (Cloud Scheduler / EventBridge)
  (Cloud Run / ECS)              │
       │                         ▼
       ├── office_manager.py     Cloud Run Jobs / ECS Tasks (one per agent)
       │        │                         │
       │        ▼                         ▼
       │   LLM API ◄──── Router ─── Supervisor
       │   (Gemini default,
       │    or LiteLLM: OpenAI/Anthropic/Bedrock)
       │
  DuckDB Text-to-SQL
       │
       ▼
  PostgreSQL (Cloud SQL / RDS — 5 databases: om, ar, ap, office_manager, finance)
       │
  File Storage (Google Drive / GCS / S3 — auto-detected)
       │
  Secrets (GCP Secret Manager / AWS Secrets Manager / env vars)
```

---

## Configuration System

This project uses a **three-tier config resolution**:

| Priority | Location | Description |
|----------|----------|-------------|
| 1 (highest) | `config/local/{name}.json` | Real tenant data (gitignored, never committed) |
| 2 | `config/{name}.json` | Sanitized template with `CHANGE_ME` (git-tracked) |
| 3 (fallback) | Empty dict + warning | If neither file exists |

**Key config files to customize:**

| File | What to Set |
|------|-------------|
| `config/local/tenant.json` | `tenant_id`, `gcp_project_id`, `oauth_allowed_domain`, `gdrive_base_folder` |
| `config/local/company-profile.json` | `company_name`, `admin_email`, `branding`, `timezone` |
| `config/local/entities.json` | Your LLC/SPV entities with PPA rates and system sizes |
| `config/local/sites.json` | Physical site addresses and GPS coordinates |
| `config/local/vendors.json` | O&M vendor contacts |
| `config/local/banks.json` | Bank login URLs (passwords never stored) |

See `config/examples/` for reference templates.

---

## The 25 Agents

| Agent | Schedule | Description |
|-------|----------|-------------|
| `file_renamer` | On demand | OCR-renames PDF financial documents |
| `ar_checker` | Tuesday 8 AM | Reconciles PPA invoices vs bank deposits |
| `bank_downloader` | 10th of month | Downloads bank statements via Playwright |
| `cash_management` | 25th of month | Cash flow analysis for all LLCs |
| `ppa_invoicing` | 2nd of month | PPA invoicing pipeline |
| `om_manager` | Daily 7 AM | AlsoEnergy alerts → triage → vendor dispatch |
| `om_weekly` | Monday 8 AM | Weekly O&M Excel report |
| `om_threads` | Daily 2 PM | Vendor thread monitoring |
| `ap_checker` | Monday 8 AM | AP invoice intake → classify → parse → file |
| `entity_calendar` | Daily 6 AM | Filing deadline tracking |
| `infra_check` | Daily 6:30 AM | External API credential health check |
| `storage_monitor` | Daily 7 AM | BESS asset monitoring |
| `bess_sizing` | On demand | BESS sizing calculator |
| `debt_register` | On demand | Amortization scheduler |
| `tax_equity` | On demand | Partnership-flip tax equity engine |
| `sale_leaseback` | On demand | Sale-leaseback accounting |
| `dscr_monitor` | 5th of month | DSCR/covenant compliance |
| `reserve_manager` | 5th of month | Reserve account tracking |
| `lender_packager` | On demand | Lender compliance reports |
| `pm_scheduler` | Daily 6:45 AM | Preventive maintenance scheduler |
| `contract_ledger` | Daily 6 AM | Contract obligation tracking |
| `rec_tracker` | 9th of month | REC/SREC + MACRS tracking |
| `curtailment_tracker` | Monthly 5th | Curtailment detection + invoicing |
| `meter_trueup` | Monthly 1st | Meter vs telemetry integrity |
| `market_feed` | Daily 6 AM | CAISO day-ahead LMP → daily averages (benchmarking only) |

---

## Deployment

### Local (Docker Compose)

```bash
docker compose up -d --build
```

Services: PostgreSQL (pgvector) + Dashboard (Flask) + Scheduler (APScheduler)

### Cloud (GCP)

```bash
# Create Pulumi stack
cp infra/gcp/Pulumi.example.yaml infra/gcp/Pulumi.<your-tenant>.yaml
# Edit with your project ID, region, domain

# Deploy everything
python deploy.py --stack <your-tenant> --cloud gcp --action all
```

### Cloud (AWS)

```bash
python deploy.py --stack <your-tenant> --cloud aws --action all
```

Full AWS parity (W12): ECR → ECS Fargate (dashboard behind an ALB with `/health`,
agent tasks driven by EventBridge Scheduler 6-field crons), RDS PostgreSQL, S3,
Secrets Manager, CloudWatch. The db-bootstrap task runs the schema/roles/grant
chain inside the VPC; `--action verify` checks `/health` 200 and enumerates the
schedules.

### Cloud (Azure)

```bash
python deploy.py --stack <your-tenant> --cloud azure --action all
```

Container Apps (dashboard + scheduled Jobs) + ACR + Key Vault + Flexible Server
(W10).

---

## Tech Stack

- **Language:** Python 3.11
- **LLM:** Google Gemini (default), OpenAI/Anthropic/Bedrock via LiteLLM
- **Database:** PostgreSQL 15 + pgvector
- **Analytics:** DuckDB (cross-database SQL)
- **Web:** Flask + Tailwind CSS
- **Infra:** Pulumi (GCP, AWS, Azure)
- **Monitoring:** AlsoEnergy, Enphase v4, Tesla Fleet API
- **Scheduler:** APScheduler (local) / Cloud Scheduler (GCP) / EventBridge Scheduler (AWS) / Container Apps Jobs (Azure)
- **Storage:** Google Drive, GCS, S3
- **Secrets:** GCP Secret Manager, AWS Secrets Manager, Azure Key Vault, env vars

---

## Testing

```bash
# Config validation
python3 -m pytest tests/test_no_business_data_in_configs.py -v

# Integration + compliance (298 tests)
python3 -m pytest tests/integration/ tests/compliance/ tests/unit/ tests/test_api_endpoints.py -v

# Docker test stack
docker compose -f docker-compose.test.yml up -d --build
```

Automated guardrails — **local CI, not GitHub Actions** (Actions is billed per
minute on a private repo; the checks run on this machine instead):
- `scripts/local-ci.sh` — the whole suite: lint, secret scan, config validation,
  Pulumi syntax, AWS guards, provider suites, AP Checker suite, dependency audits
- `scripts/install-git-hooks.sh` — wires it into git as `pre-commit` (fast
  subset) and `pre-push` (full run), so it gates the push rather than the PR
- `.gitleaks.toml` — rules for the secret scan, which scans an export of the
  tracked tree rather than the working directory (gitignored tenant data would
  otherwise report 85 false hits on a clean repo)

---

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Configuration Guide](docs/CONFIGURATION.md)
- [Deployment Guide](docs/DEPLOYMENT.md)
- [Setup Guide](docs/SETUP.md)
- [Environment Variables](docs/environment-variables.md)
- [Tech Stack](docs/TECH_STACK.md)
- [Open-Source Remediation Plan](docs/internal/OPENSOURCE_REMEDIATION_PLAN.md)

---

## License

Released under the [MIT License](LICENSE). © 2026 CleanFin LLC.

Some dependencies use other licenses. In particular, **PyMuPDF is AGPL-3.0**.
See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) before you redistribute
or host this software. Contributions are welcome: read
[CONTRIBUTING.md](CONTRIBUTING.md), the [Code of Conduct](CODE_OF_CONDUCT.md)
and the [Security Policy](SECURITY.md).