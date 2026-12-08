"""Alembic env.py for finance_db — delegates to shared helper."""
from __future__ import annotations
from migrations._env_shared import run_migrations

run_migrations("finance_db")