#!/usr/bin/env bash
# local-backup.sh — Daily backup of the LOCAL Docker Postgres (production).
#
# Wraps scripts/db-backup.py with the local-Docker connection env and prunes
# old backup sets. Output format (backups/<timestamp>/<db>.sql.gz) is exactly
# what db/local-init/restore.sh consumes on a fresh `docker compose up`.
#
# Scheduled via Windows Task Scheduler (daily 02:00):
#   schtasks /Create /SC DAILY /ST 02:00 /TN "SIPP Local DB Backup" \
#     /TR "wsl.exe bash <repo>/scripts/local-backup.sh"
#
# Manual run:  bash scripts/local-backup.sh
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

# Post-W5-cutover (2026-08-14): cloud is production, so the SCHEDULED backup
# must dump Cloud SQL. The Windows Task Scheduler entry still points here
# (retargeting it needs the owner's interactive password), so this entry
# point follows the deploy profile instead of trusting the task to be
# updated — the stale-task trap this script's own history documents.
if grep -qE '^DEPLOY_PROFILE=cloud' .env.local 2>/dev/null; then
  echo "DEPLOY_PROFILE=cloud — delegating to scripts/cloud-backup.sh (cloud is production)"
  exec bash "$REPO_DIR/scripts/cloud-backup.sh"
fi

KEEP=14   # backup sets to retain

# shellcheck source=scripts/backup-sets.sh
. "$REPO_DIR/scripts/backup-sets.sh"
BEFORE="$(newest_backup_set "$REPO_DIR/backups")"

LOG_DIR="$REPO_DIR/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/local-backup.log"

{
  echo ""
  echo "===== SIPP local backup $(date -Iseconds) ====="

  # Local Docker Postgres. The published port is ASKED FOR, never hardcoded:
  # this script sat at 5433 while compose published 15433, so every scheduled
  # run failed to connect and `backups/` stayed empty from 2026-07-24 until
  # 2026-08-08. Derive it, fall back to the current compose value, and let the
  # environment override.
  export DB_HOST=127.0.0.1
  DB_PORT="${DB_PORT:-$(docker compose port postgres 5432 2>/dev/null | sed 's/.*://' | tr -d '[:space:]' || true)}"
  export DB_PORT="${DB_PORT:-15433}"
  export DB_USER=sipp_app
  export DB_PASSWORD="${DB_PASSWORD:-$(grep -E '^DB_PASSWORD=' .env.local 2>/dev/null | cut -d= -f2- || true)}"
  export DB_PASSWORD="${DB_PASSWORD:-sipp_local}"

  python3 scripts/db-backup.py

  # A backup that failed must be LOUD. The previous version could not connect
  # at all, and nothing said so: the log was never written, backups/ stayed
  # empty, and it looked like a working nightly job for two weeks. Assert that
  # this run actually produced a readable set before pruning anything.
  NEWEST_NAME="$(newest_backup_set "$REPO_DIR/backups")"
  # A set that was already there before this run is not proof this run wrote one.
  if [ -z "$NEWEST_NAME" ] || [ "$NEWEST_NAME" = "$BEFORE" ]; then
    echo "FATAL: no backup set produced — nothing was written to backups/"
    exit 1
  fi
  NEWEST="$REPO_DIR/backups/$NEWEST_NAME/"
  for f in "$NEWEST"*.sql.gz; do
    [ -e "$f" ] || { echo "FATAL: $NEWEST contains no .sql.gz dumps"; exit 1; }
    gzip -t "$f" || { echo "FATAL: corrupt dump $f"; exit 1; }
  done
  echo "verified backup set: $NEWEST ($(ls -1 "$NEWEST"*.sql.gz | wc -l) dumps)"

  # Prune: keep the newest $KEEP timestamped sets. The glob is restricted to
  # timestamp-named sets on purpose — a bare */ also matched cloud/ and the
  # cloud-final-preteardown-* archives, which would have been rm -rf'd the
  # moment 14 newer sets existed. Archives are not part of the rotation.
  prune_backup_sets "$REPO_DIR/backups" "$KEEP"

  echo "===== done $(date -Iseconds) ====="
} >> "$LOG" 2>&1
