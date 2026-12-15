#!/usr/bin/env python3
"""Debt Register — load executed debt terms + amortization schedules.

Thin wrapper over the canonical finance seeder
(scripts/sync_finance_terms.py::sync_debt), which reads config/debt.json into
finance.debt_instruments + covenants and builds finance.debt_schedule — using
each instrument's executed `actual_schedule` when present, else the
amortization engine. Kept as a delegating wrapper (rather than a parallel
implementation) so the dashboard "Debt Register" agent and the unified sync
never drift out of step with the schema again.
"""
import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.sync_finance_terms import sync_debt


def main():
    parser = argparse.ArgumentParser(description="Debt Register — amortization pipeline")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    print("=== Debt Register ===")
    sync_debt(args.dry_run)
    print("=== Debt Register Complete ===")


if __name__ == "__main__":
    main()
