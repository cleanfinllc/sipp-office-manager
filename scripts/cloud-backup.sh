#!/usr/bin/env bash
# cloud-backup.sh — Daily backup of PRODUCTION (Cloud SQL, post-W5-cutover).
#
# Successor to local-backup.sh as the scheduled backup: since 2026-08-14
# cloud is production (docs/internal/DECISIONS.md), so the offline backups/ convention
# follows it. Dumps all five databases through the Cloud SQL Auth Proxy and
# prunes old sets with the same 14-set rotation. Output format
# (backups/<timestamp>/<db>.sql.gz) is unchanged — db-restore.py and
# db/local-init/restore.sh consume these for DR onto the local stack.
#
# Scheduled via Windows Task Scheduler (daily 02:00):
#   schtasks /Change /TN "SIPP Local DB Backup" \
#     /TR "wsl.exe bash <repo>/scripts/cloud-backup.sh"
#
# Manual run:  bash scripts/cloud-backup.sh
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

KEEP=14   # backup sets to retain

# shellcheck source=scripts/backup-sets.sh
. "$REPO_DIR/scripts/backup-sets.sh"
BEFORE="$(newest_backup_set "$REPO_DIR/backups")"

LOG_DIR="$REPO_DIR/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/cloud-backup.log"

{
  echo ""
  echo "===== SIPP cloud backup $(date -Iseconds) ====="

  # Cloud SQL through the auth proxy. Its port comes from the proxy script
  # (db.connection.cloud_sql_proxy_port, deliberately not 5432). The proxy
  # manager validates ADC and starts the proxy if it is not already listening.
  PROXY_PORT="$(python3 scripts/cloud-sql-proxy.py port)"
  PROXY_WAS_UP=0
  if (exec 3<>"/dev/tcp/127.0.0.1/$PROXY_PORT") 2>/dev/null; then PROXY_WAS_UP=1; fi
  python3 scripts/cloud-sql-proxy.py ensure
  # A proxy this run started is stopped when it ends, pass or fail: one left
  # running is an open door to production for every tool on this machine
  # (2026-12-01: started by a backup, still up a week later).
  if [ "$PROXY_WAS_UP" = 0 ]; then
    trap 'python3 scripts/cloud-sql-proxy.py stop >/dev/null 2>&1 || true' EXIT
  fi

  export DB_HOST=127.0.0.1
  export DB_PORT="$PROXY_PORT"
  export DB_USER=sipp_app
  # Post-cutover .env.local DB_PASSWORD IS the cloud sipp_app password (one
  # credential across cloud and the local DR copy). Secret Manager fallback
  # lives inside db-backup.py.
  export DB_PASSWORD="${DB_PASSWORD:-$(grep -E '^DB_PASSWORD=' .env.local 2>/dev/null | cut -d= -f2- || true)}"

  python3 scripts/db-backup.py

  # Same verification as local-backup.sh: prove this run produced a readable
  # set before pruning anything.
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

  # Prune: newest $KEEP timestamped sets only — archives (cloud/,
  # cloud-final-preteardown-*) are not part of the rotation.
  prune_backup_sets "$REPO_DIR/backups" "$KEEP"

  echo "===== done $(date -Iseconds) ====="
} >> "$LOG" 2>&1
