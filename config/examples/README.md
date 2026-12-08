# Configuration Examples

This directory contains example configuration files for sipp-office-manager. These are templates that can be used as starting points for setting up the system for a new company.

## Files

| File | Purpose |
|------|---------|
| `company-profile.json` | Company identity (name, address, admin contact) |
| `entities.json` | Legal entities/LLCs with banking and defaults |
| `sites.json` | Solar sites with monitoring system mappings |
| `ppa-contacts.json` | PPA counterparty contacts for invoicing |
| `banks.json` | Bank account configurations |
| `payment-schedule.json` | Monthly payment schedule |
| `vendors.json` | Vendor contacts and assignments |
| `monitoring.json` | Monitoring system configuration |
| `storage.json` | Document storage backend settings |
| `ap-vendor-map.json` | AP vendor keyword mappings |

## Usage

1. Copy all example files to your main `config/` directory
2. Edit each file to match your company's data
3. Run the setup wizard or manually verify all configurations

## Environment Variable

To use a different config directory, set the `BUSINESS_CONFIG_DIR` environment variable:

```bash
# Linux/Mac
export BUSINESS_CONFIG_DIR=/path/to/your/config

# Windows PowerShell
$env:BUSINESS_CONFIG_DIR = "C:\path\to\your\config"

# Windows CMD
set BUSINESS_CONFIG_DIR=C:\path\to\your\config
```

This allows you to maintain multiple company configurations and switch between them easily.

## Getting Started

For first-time setup, refer to the main README and follow the setup wizard:

```bash
python setup/00-welcome.py
```

The wizard will guide you through filling in all required configuration values.