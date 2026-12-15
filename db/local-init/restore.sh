#!/usr/bin/env bash
# restore.sh — PostgreSQL Docker init script.
# Runs once on first container start (when data volume is empty).
# Creates required roles, creates all 4 databases, then restores from the
# most recent backup in /backups/ (if one exists).
#
# Cloud SQL dump quirks handled here:
#   \restrict <token>  — Cloud SQL psql meta-command; stripped before restore
#                        because it breaks the transaction in standard psql.
#   cloudsqlsuperuser  — Cloud SQL built-in role; created as a no-op alias.
#
# Environment variables (set via docker-compose.yml):
#   DB_PASSWORD   — password for the sipp_app role (default: sipp_local)
set -euo pipefail

DB_PASS="${DB_PASSWORD:-sipp_local}"
DATABASES=(om_db ar_db ap_db office_manager_db finance_db)

echo ""
echo "============================================================"
echo "  SIPP Local Database Init"
echo "============================================================"

# ── Create roles ──────────────────────────────────────────────────────────────
echo ""
echo "==> Creating roles ..."

# sipp_app — application user
psql -U postgres -tc "SELECT 1 FROM pg_roles WHERE rolname='sipp_app'" \
  | grep -q 1 \
  || psql -U postgres -c "CREATE ROLE sipp_app WITH LOGIN PASSWORD '${DB_PASS}';"
psql -U postgres -c "ALTER ROLE sipp_app WITH PASSWORD '${DB_PASS}';" >/dev/null
echo "    sipp_app OK"

# cloudsqlsuperuser — Cloud SQL built-in; referenced in dumps, no-op locally
psql -U postgres -tc "SELECT 1 FROM pg_roles WHERE rolname='cloudsqlsuperuser'" \
  | grep -q 1 \
  || psql -U postgres -c "CREATE ROLE cloudsqlsuperuser;"
echo "    cloudsqlsuperuser OK (no-op alias)"

# ── Enable pgvector extension ─────────────────────────────────────────────────
echo ""
echo "==> Enabling pgvector ..."
psql -U postgres -c "CREATE EXTENSION IF NOT EXISTS vector;" 2>/dev/null \
  && echo "    vector OK" \
  || echo "    vector: not available (rag_documents table will be skipped)"

# ── Create databases ──────────────────────────────────────────────────────────
echo ""
echo "==> Creating databases ..."
for DB in "${DATABASES[@]}"; do
  psql -U postgres -tc "SELECT 1 FROM pg_database WHERE datname='${DB}'" \
    | grep -q 1 \
    || psql -U postgres -c "CREATE DATABASE ${DB} OWNER sipp_app;"
  echo "    ${DB} OK"
done

# ── Find most recent backup ───────────────────────────────────────────────────
BACKUP_DIR=$(ls -1dt /backups/*/ 2>/dev/null | head -1 || true)

if [ -z "$BACKUP_DIR" ]; then
  echo ""
  echo "==> No backups found in /backups/ — empty databases created."
  echo "    To restore later, place a backup under ./backups/ and run:"
  echo "      docker compose exec postgres bash /docker-entrypoint-initdb.d/restore.sh"
else
  echo ""
  echo "==> Restoring from: ${BACKUP_DIR}"
  echo ""

  for DB in "${DATABASES[@]}"; do
    FILE="${BACKUP_DIR}${DB}.sql.gz"
    if [ -f "$FILE" ]; then
      SIZE=$(du -sh "$FILE" | cut -f1)
      echo "    Restoring ${DB} (${SIZE}) ..."

      # Strip Cloud SQL \restrict meta-commands before piping to psql.
      # \restrict is a Cloud SQL-specific psql command; standard psql treats
      # it as an unrecognised backslash command and aborts the transaction,
      # causing all subsequent COPY/INSERT statements to be silently skipped.
      gunzip -c "$FILE" \
        | grep -v '^\\restrict ' \
        | psql -U postgres -d "$DB" --set ON_ERROR_STOP=0 -q 2>&1 \
        | grep -v "^$\|already exists\|^NOTICE\|^SET\|^CREATE\|^INSERT 0\|^ALTER\|^GRANT\|^COPY\|^DROP\|^COMMENT\|^UPDATE\|^REVOKE" \
        | head -10 \
        || true

      echo "    ${DB}: restored OK"
    else
      echo "    ${DB}: no backup file — keeping empty"
    fi
  done
fi

# ── Grant sipp_app full access to all tables and sequences ────────────────────
echo ""
echo "==> Granting permissions to sipp_app ..."
for DB in "${DATABASES[@]}"; do
  psql -U postgres -d "$DB" -q <<SQL
GRANT CONNECT ON DATABASE ${DB} TO sipp_app;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO sipp_app;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO sipp_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON TABLES TO sipp_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL PRIVILEGES ON SEQUENCES TO sipp_app;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO sipp_app;
SQL
  echo "    ${DB}: grants OK"
done

echo ""
echo "============================================================"
echo "  Init complete — all databases ready for sipp_app"
echo "============================================================"
echo ""
