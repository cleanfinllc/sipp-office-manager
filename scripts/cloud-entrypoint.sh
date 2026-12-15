#!/bin/bash
# ============================================================================
# cloud-entrypoint.sh — Cloud Run container entrypoint
# ============================================================================
# Runs inside the Docker container before the agent command.
# Reads secrets from environment variables (mounted by Cloud Run from Secret Manager)
# and writes them to the file paths that each agent expects.
#
# Required env vars (set via --set-env-vars in Cloud Run):
#   SECRET_GMAIL_TOKEN_INVOICING  — JSON string from token-invoicing.json
#   SECRET_GMAIL_TOKEN_OM         — JSON string from token-om.json
#   SECRET_GMAIL_TOKEN_AP         — JSON string from token-ap.json
#   SECRET_GMAIL_TOKEN_AR         — JSON string from token-ar.json
#   SECRET_GMAIL_TOKEN_CASH       — JSON string from token-cash.json
#   SECRET_QBO_CREDS              — JSON string from qbo-creds.json
#   SECRET_PLAID_TOKENS           — JSON string from plaid_tokens.json
#   SECRET_PLAID_CONFIG           — JSON string from plaid_config.json
#   SECRET_MCP_POWERTRACK_TOKENS  — JSON string from mcp_powertrack_tokens.json
#   GOOGLE_CREDENTIALS_JSON       — Google OAuth client credentials JSON
#   GCS_BUCKET                    — GCS bucket name (for config download)
# ============================================================================

set -e

# CLOUD_RUN means "this is a GCP Cloud Run container" to several call sites
# (e.g. dashboard/blueprints/ops.py routes agent runs into gcloud auth when it
# is set). On Azure the pulumi program deliberately sets CLOUD_PLATFORM=azure
# and NOT CLOUD_RUN — re-exporting it unconditionally here silently undid that
# and re-armed every CLOUD_RUN-means-GCP branch. Only claim Cloud Run when the
# platform actually is GCP (or predates CLOUD_PLATFORM entirely).
if [ -z "${CLOUD_PLATFORM:-}" ] || [ "${CLOUD_PLATFORM}" = "gcp" ]; then
    export CLOUD_RUN=1
fi

WORKDIR="/app"
CREDS_DIR="${WORKDIR}/credentials"

# A whitespace-only secret means "not configured" — never a value to write.
# deploy.py seeds every unpopulated secret with a WHITESPACE-ONLY version
# because Cloud Run refuses a secret-ref that resolves to no version and
# Secret Manager rejects a truly empty payload; consumers strip. `[ -n ]` is
# TRUE for "\n", so the guards below used to write that placeholder — and
# because config/local/ is baked into the image, writing it there DESTROYED
# real credentials at container start rather than merely failing to supply
# them. Measured on Plaid: PASS at 4-7ms through 2026-08-17T13:58, then FAIL
# at 0ms from 2026-08-18T13:33, the first run after 3c0799e added the
# config/local write. The commit that fixed Plaid's provisioning location is
# what broke Plaid.
has_secret() {
    [ -n "$(printf '%s' "${1:-}" | tr -d '[:space:]')" ]
}

echo "[cloud-entrypoint] Setting up cloud runtime environment..."

# ── 1. Create credential directories ──────────────────────────────────────────

mkdir -p "${CREDS_DIR}"
mkdir -p "${WORKDIR}/modules/ap-checker/scripts"
mkdir -p "${WORKDIR}/modules/ar-checker"
mkdir -p "${WORKDIR}/modules/cash-management/scripts"
mkdir -p "${WORKDIR}/modules/om-manager/scripts"
mkdir -p "${WORKDIR}/modules/ppa-invoicing/scripts"
mkdir -p "${WORKDIR}/logs"
mkdir -p "${WORKDIR}/data"
mkdir -p "${WORKDIR}/db"

# ── 2. Write Google OAuth credentials.json (shared by all Gmail-using agents) ─

if has_secret "${GOOGLE_CREDENTIALS_JSON:-}"; then
    echo "${GOOGLE_CREDENTIALS_JSON}" > "${CREDS_DIR}/credentials.json"
    # Copy to each module that expects it
    cp "${CREDS_DIR}/credentials.json" "${WORKDIR}/modules/ap-checker/scripts/credentials.json" 2>/dev/null || true
    cp "${CREDS_DIR}/credentials.json" "${WORKDIR}/modules/om-manager/scripts/credentials.json" 2>/dev/null || true
    echo "[cloud-entrypoint] ✓ Google credentials.json written"
fi

# ── 3. Write Gmail OAuth tokens ───────────────────────────────────────────────

if has_secret "${SECRET_GMAIL_TOKEN_INVOICING:-}"; then
    echo "${SECRET_GMAIL_TOKEN_INVOICING}" > "${CREDS_DIR}/token-invoicing.json"
    echo "[cloud-entrypoint] ✓ Gmail token (invoicing) written"
fi

if has_secret "${SECRET_GMAIL_TOKEN_OM:-}"; then
    echo "${SECRET_GMAIL_TOKEN_OM}" > "${CREDS_DIR}/token-om.json"
    echo "[cloud-entrypoint] ✓ Gmail token (OM) written"
fi

if has_secret "${SECRET_GMAIL_TOKEN_AP:-}"; then
    echo "${SECRET_GMAIL_TOKEN_AP}" > "${CREDS_DIR}/token-ap.json"
    echo "[cloud-entrypoint] ✓ Gmail token (AP) written"
fi

if has_secret "${SECRET_GMAIL_TOKEN_AR:-}"; then
    echo "${SECRET_GMAIL_TOKEN_AR}" > "${CREDS_DIR}/token-ar.json"
    echo "[cloud-entrypoint] ✓ Gmail token (AR) written"
fi

if has_secret "${SECRET_GMAIL_TOKEN_CASH:-}"; then
    echo "${SECRET_GMAIL_TOKEN_CASH}" > "${CREDS_DIR}/token-cash.json"
    echo "[cloud-entrypoint] ✓ Gmail token (cash) written"
fi

# Dedicated Drive-scoped OAuth token used by GDriveFileStore for all Drive ops.
# Required whenever tenant.json sets gmail_auth="service_account", which is the
# mode this tenant runs. core/google_delegation.py resolves the key from
# GMAIL_SA_KEY_FILE -> GOOGLE_APPLICATION_CREDENTIALS -> the default path below,
# and until 2026-08-16 none of the three existed in a job container: every mail
# check failed with "no service-account key found" and took eight agents with
# it. The token-*.json files written above are the OAuth-mode credential shape,
# which delegation never reads — having them is not a substitute for this.
# GMAIL_SA_KEY_FILE is exported explicitly rather than relying on the default
# path, so the resolution is visible in the environment when debugging.

if has_secret "${SECRET_GMAIL_SA_KEY:-}"; then
    echo "${SECRET_GMAIL_SA_KEY}" > "${CREDS_DIR}/sipp-runner-key.json"
    chmod 600 "${CREDS_DIR}/sipp-runner-key.json" 2>/dev/null || true
    export GMAIL_SA_KEY_FILE="${CREDS_DIR}/sipp-runner-key.json"
    echo "[cloud-entrypoint] ✓ Gmail delegation SA key written"
fi

# ── 4. Write QBO credentials ─────────────────────────────────────────────────

if has_secret "${SECRET_QBO_CREDS:-}"; then
    # CANONICAL location (2026-06-12): credentials/qbo-creds.json is what
    # fetch-qbo-costs.py reads. This line was missing until 2026-08-17 — the
    # entrypoint wrote only modules/{ar-checker,om-manager}/qbo-creds.json,
    # which predate the canonicalization and nothing reads any more, so
    # om_weekly's QBO cost fetch failed with "qbo-creds.json not found" in
    # EVERY cloud run since June while the report shipped without cost data.
    # Found by the GUI sweep's supervisor review flagging risk HIGH on an rc=0
    # run. Those two module writes were dropped once the fixed image rolled
    # (2026-08-17): they are the exact paths test_credential_canonical_paths.py
    # lists as FORBIDDEN, and a second copy of a credential is how a rotation
    # silently diverges. That guard could not see them because it scanned only
    # *.py — it now scans shell too.
    echo "${SECRET_QBO_CREDS}" > "${CREDS_DIR}/qbo-creds.json"
    chmod 600 "${CREDS_DIR}/qbo-creds.json" 2>/dev/null || true
    echo "[cloud-entrypoint] ✓ QBO credentials written"
fi

# ── 5. Write Plaid tokens + config ────────────────────────────────────────────

if has_secret "${SECRET_PLAID_TOKENS:-}"; then
    echo "${SECRET_PLAID_TOKENS}" > "${WORKDIR}/modules/cash-management/scripts/plaid_tokens.json"
    echo "[cloud-entrypoint] ✓ Plaid tokens written"
fi

if has_secret "${SECRET_PLAID_CONFIG:-}"; then
    # CANONICAL location first: 1-fetch-balances.py — the only runtime reader
    # of the Plaid config AND of the access tokens inside it — resolves
    # config_path("plaid-config.json"), i.e. config/local/ then config/.
    # Note the name differs from the module copy: plaid-config.json (hyphen),
    # not plaid_config.json. Until 2026-08-17 the entrypoint wrote ONLY the
    # module path, so the mounted secret was never what the reader loaded; it
    # worked solely because config/local/ happens to be baked into the image.
    # Same provisioned-but-wrong-location class as qbo-creds above.
    mkdir -p "${WORKDIR}/config/local"
    echo "${SECRET_PLAID_CONFIG}" > "${WORKDIR}/config/local/plaid-config.json"
    chmod 600 "${WORKDIR}/config/local/plaid-config.json" 2>/dev/null || true
    # infra_check's plaid probe falls back to this module path — kept.
    echo "${SECRET_PLAID_CONFIG}" > "${WORKDIR}/modules/cash-management/scripts/plaid_config.json"
    echo "[cloud-entrypoint] ✓ Plaid config written"
fi

# ── 6. Write SunWest encrypted credentials ───────────────────────────────────

if has_secret "${SECRET_SUNWEST_CREDS:-}"; then
    mkdir -p "${CREDS_DIR}/encrypted"
    echo "${SECRET_SUNWEST_CREDS}" > "${CREDS_DIR}/encrypted/sunwest-creds.json"
    echo "[cloud-entrypoint] ✓ SunWest encrypted credentials written"
fi

# ── 7. Write AlsoEnergy API credentials ──────────────────────────────────────

if has_secret "${AE_CREDENTIALS:-}"; then
    echo "${AE_CREDENTIALS}" > "${CREDS_DIR}/ae-credentials.json"
    echo "[cloud-entrypoint] ✓ AlsoEnergy API credentials written"
fi

# ── 7b. Write incorp.com credentials ─────────────────────────────────────────

if has_secret "${INCORP_CREDS:-}"; then
    echo "${INCORP_CREDS}" > "${CREDS_DIR}/incorp-creds.json"
    echo "[cloud-entrypoint] ✓ incorp credentials written"
fi

# ── 7c. Write PowerTrack MCP OAuth token ─────────────────────────────────────
# mcp_oauth.py writes back to Secret Manager on every token refresh, keeping
# this secret current so the next cold-start container picks up fresh tokens.

if has_secret "${SECRET_MCP_POWERTRACK_TOKENS:-}"; then
    echo "${SECRET_MCP_POWERTRACK_TOKENS}" > "${CREDS_DIR}/mcp_powertrack_tokens.json"
    chmod 600 "${CREDS_DIR}/mcp_powertrack_tokens.json" 2>/dev/null || true
    echo "[cloud-entrypoint] ✓ PowerTrack MCP OAuth token written"
fi

# ── 7d. Write EIA API key ─────────────────────────────────────────────────────
# EIA v2 retail-sales API key. infra/*/__main__.py injects SECRET_EIA_API_KEY
# from the eia-api-key secret; consumers read the canonical file
# credentials/eia-api-key.json (see run-infra-check.py::check_eia_api and
# scripts/fetch_utility_rates.py::_env). Kept as a one-line JSON object so it
# satisfies the same env-first/file-fallback reader as other creds.

if has_secret "${SECRET_EIA_API_KEY:-}"; then
    echo "${SECRET_EIA_API_KEY}" > "${CREDS_DIR}/eia-api-key.json"
    chmod 600 "${CREDS_DIR}/eia-api-key.json" 2>/dev/null || true
    echo "[cloud-entrypoint] ✓ EIA API key written"
fi

# ── 8. Download config files from GCS (if GCS_BUCKET is set) ─────────────────

if [ -n "${GCS_BUCKET:-}" ]; then
    echo "[cloud-entrypoint] Downloading config files from gs://${GCS_BUCKET}/config/..."
    # Use gsutil if available, otherwise use Python
    if command -v gsutil &>/dev/null; then
        gsutil -m cp -r "gs://${GCS_BUCKET}/config/*" "${WORKDIR}/config/" 2>/dev/null || true
        # Download module-specific configs
        for module_dir in modules/*/; do
            module_name=$(basename "$module_dir")
            gsutil -m cp -r "gs://${GCS_BUCKET}/modules/${module_name}/*" "${module_dir}" 2>/dev/null || true
        done
    else
        python3 -c "
import os
from google.cloud import storage
bucket_name = os.environ.get('GCS_BUCKET')
if bucket_name:
    client = storage.Client()
    bucket = client.bucket(bucket_name)
    for blob in bucket.list_blobs(prefix='config/'):
        if blob.name.endswith('.json'):
            local_path = os.path.join('${WORKDIR}', blob.name)
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            blob.download_to_filename(local_path)
            print(f'  Downloaded: {blob.name}')
    for blob in bucket.list_blobs(prefix='modules/'):
        if blob.name.endswith('.json'):
            local_path = os.path.join('${WORKDIR}', blob.name)
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            blob.download_to_filename(local_path)
            print(f'  Downloaded: {blob.name}')
" 2>/dev/null || echo "[cloud-entrypoint] Warning: Could not download configs from GCS"
    fi
    echo "[cloud-entrypoint] ✓ Config files downloaded"
fi

# ── 9. Run DB migrations (dashboard container only) ──────────────────────────
# Agents are stateless job runners and don't run migrations. The dashboard
# service runs migrations on every cold start so schema changes propagate to
# production automatically on the next deploy without a separate manual step.
# Failure is non-fatal (warn + continue) so a transient DB hiccup doesn't
# prevent the container from starting.

if [ -z "${AGENT_MODULE:-}" ]; then
    if [ "${CLOUD_PLATFORM:-}" = "azure" ] || [ "${CLOUD_PLATFORM:-}" = "aws" ]; then
        # On Azure AND AWS the sipp-db-bootstrap task/job is the migration
        # path (it holds the admin credentials); the dashboard container only
        # carries the APP password, so this migrate could never authenticate as
        # the DDL role — it WARNed on every cold start while doing nothing
        # (W10 live finding 2, extended to AWS in W12 PR 6).
        echo "[cloud-entrypoint] Skipping DB migrations (CLOUD_PLATFORM=${CLOUD_PLATFORM} — sipp-db-bootstrap owns migrations)"
    else
        echo "[cloud-entrypoint] Running DB migrations..."
        python3 scripts/db_migrate.py upgrade head || \
            echo "[cloud-entrypoint] WARN: DB migration failed — check logs; app will still start"
        echo "[cloud-entrypoint] ✓ DB migrations complete"
    fi
fi

# ── 10. Execute the agent ─────────────────────────────────────────────────────

if [ -n "${AGENT_MODULE:-}" ]; then
    echo "[cloud-entrypoint] Setup complete. Running agent: ${AGENT_MODULE}"
    echo ""
    exec python3 office_manager.py run "${AGENT_MODULE}" "$@"
else
    echo "[cloud-entrypoint] Setup complete. No AGENT_MODULE set — executing CMD."
    echo ""
    exec "$@"
fi
