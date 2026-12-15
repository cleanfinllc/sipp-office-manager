# =============================================================================
# Dockerfile — SIPP Office Manager
# =============================================================================
# Multi-target: build once, deploy two images.
#
#   docker build --target agents    -t sipp-jobs .
#   docker build --target dashboard -t sipp-dashboard .
#
# Shared base installs Python deps in a builder stage, then copies into a
# slim runtime.  Secrets are injected at runtime by cloud-entrypoint.sh
# (never baked into images).
# =============================================================================

# Pin version for reproducibility — bump only when testing a new minor
ARG PYTHON_VERSION=3.11.9

# UID/GID for the appuser inside the container.
# Default 1000 matches the first non-root user on most Linux hosts, so
# bind-mounted directories (./modules, ./logs, ./credentials) are writable.
# Cloud deployments don't use bind mounts so the value is irrelevant there.
ARG APP_UID=1000
ARG APP_GID=1000

# ── Stage 0: Compile Tailwind CSS ────────────────────────────────────────────
# Generates dashboard/static/tailwind.css from the template.
# Runs in isolation so Node never touches the Python image.
FROM node:20-slim AS tailwind-builder
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts
COPY dashboard/static/tailwind.src.css ./dashboard/static/
COPY dashboard/templates/ ./dashboard/templates/
COPY dashboard/app.py ./dashboard/
RUN ./node_modules/.bin/tailwindcss \
    -i dashboard/static/tailwind.src.css \
    -o dashboard/static/tailwind.css \
    --minify

# ── Stage 1: Build dependencies ──────────────────────────────────────────────
FROM python:${PYTHON_VERSION}-slim AS builder

RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache \
    pip install --no-cache-dir --prefix=/install -r requirements.txt

# ── Stage 2: Shared runtime base (NO SOURCE CODE) ────────────────────────────
# Keep this stage independent of source code so target-specific installs
# (playwright, curl) stay cached when only app code changes.
FROM python:${PYTHON_VERSION:-3.11.9}-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd -r -g ${APP_GID} appuser && \
    useradd -r -u ${APP_UID} -g appuser -d /app -s /sbin/nologin appuser

WORKDIR /app

COPY --from=builder /install /usr/local

# Trust certifi's CA bundle, not the base image's.
#
# The slim image's ca-certificates ages with the base tag: CAISO OASIS serves a
# perfectly valid Sectigo chain that the host validates, while the container
# rejected it as "self-signed certificate in certificate chain" — the chain
# terminates at a root Debian has since distrusted. market_feed burned all four
# retries per node on it (194s, 0 rows) while its earlier "successes" were a
# 0.37s static fallback that never called CAISO at all.
#
# The same certifi bundle was already in the image via pip and validates the
# cert correctly; it just was not what OpenSSL consulted. pip keeps it current,
# so this does not re-rot as the base tag ages — which is exactly how the
# system bundle got here.
#
# Symlinked to a stable path so it survives a PYTHON_VERSION bump (certifi
# lives under a version-specific site-packages directory). REQUESTS_CA_BUNDLE
# covers `requests`, which ignores SSL_CERT_FILE.
RUN ln -sf "$(python3 -c 'import certifi; print(certifi.where())')" \
        /etc/ssl/certifi-cacert.pem && \
    python3 -c "import ssl; ssl.create_default_context(cafile='/etc/ssl/certifi-cacert.pem')"
ENV SSL_CERT_FILE=/etc/ssl/certifi-cacert.pem \
    REQUESTS_CA_BUNDLE=/etc/ssl/certifi-cacert.pem

RUN mkdir -p /app/logs /app/data /app/db /app/credentials && \
    chown -R appuser:appuser /app

ENTRYPOINT ["scripts/cloud-entrypoint.sh"]

# ── Target: agents (Cloud Run Jobs) ──────────────────────────────────────────
FROM base AS agents
USER root

# OCR system binaries for file_renamer. pytesseract and pdf2image are thin
# wrappers that SHELL OUT — `tesseract` and poppler's `pdftoppm` — so the pip
# wheels import cleanly on an image without these and fail at the first call,
# mid-run, on whichever PDF first needs the fallback. Installed here (the
# `agents` stage) rather than `base`: this stage is what Cloud Run Jobs,
# local-scheduler and local-dashboard all derive from, while the cloud
# `dashboard` service only TRIGGERS jobs and never renames a PDF itself.
#
# file_renamer was cloud_run: false until 2026-09-09 — Windows-only back when
# it scanned J:\Invoices\Inbox — so the image never needed these. The
# 2026-07-25 Drive migration removed its last local dependency and the flag
# outlived the reason. tests/unit/test_ocr_binaries_in_image.py DERIVES the
# requirement from that flag, so it fails if the agent is cloud-eligible and
# the binaries are absent.
#
# Before the Playwright install so it stays cached across source-only changes;
# tesseract-ocr-eng is pulled in as a dependency but named explicitly because
# tesseract exits 1 with "Failed loading language 'eng'" if it is ever dropped.
#
# libatomic1: Playwright >= 1.65 bundles a Node driver linked against
# libatomic.so.1, which python:*-slim does not ship. Without it the very first
# `playwright install` below dies with exit 127 ("error while loading shared
# libraries: libatomic.so.1") — found 2026-11-13 when a requirements change
# re-resolved playwright from 1.64 to 1.65.1 and the cached layer was gone.
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-eng \
    poppler-utils \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Install Playwright Chromium BEFORE copying source — keeps this 22s step cached
# across all source-only changes.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install --with-deps chromium && \
    chmod -R 755 /ms-playwright && \
    rm -rf /var/lib/apt/lists/*

# Build provenance. Baked here so a running container can say WHICH source it
# was built from — the dashboard bakes code into the image, so a container left
# running across a fix serves the old code and its failures look like live bugs.
# Curtailment run #902 failed on a UniqueViolation three minutes after the
# ON CONFLICT fix was committed, purely because the image predated it.
# Passed by scripts/local-deploy.sh via .env; "unknown" when built by hand.
ARG GIT_SHA=unknown
ARG GIT_DIRTY=unknown
ARG BUILD_TIME=unknown

# Now copy source — this layer invalidates on any file change but is fast (<1s)
COPY --chown=appuser:appuser . .
RUN printf '{"git_sha":"%s","git_dirty":"%s","build_time":"%s"}\n' \
      "$GIT_SHA" "$GIT_DIRTY" "$BUILD_TIME" > /app/build-info.json && \
    chown appuser:appuser /app/build-info.json
RUN find . -name "*.sh" -exec sed -i 's/\r$//' {} + && \
    find . -name "*.py" -exec sed -i 's/\r$//' {} + && \
    chmod +x scripts/cloud-entrypoint.sh && \
    chown -R appuser:appuser /app
USER appuser
# No CMD — AGENT_MODULE env var is set per Cloud Run Job;
# cloud-entrypoint.sh runs: python office_manager.py run $AGENT_MODULE

# ── Target: dashboard (Cloud Run Service) ────────────────────────────────────
FROM base AS dashboard

ENV PORT=5050

# Install curl BEFORE copying source — keeps apt-get cached across code changes
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Provenance — ARGs are PER-STAGE in Docker, and this block existed only in
# the sibling `agents` stage, so every cloud dashboard image reported
# git_sha=unknown on /health while local containers (built from
# local-dashboard, which is FROM agents) carried real provenance. The
# stale-image machinery was blind exactly where it matters most.
ARG GIT_SHA=unknown
ARG GIT_DIRTY=unknown
ARG BUILD_TIME=unknown

COPY --chown=appuser:appuser . .
# Overwrite with the freshly compiled CSS (always in sync with the template)
COPY --from=tailwind-builder --chown=appuser:appuser /build/dashboard/static/tailwind.css dashboard/static/tailwind.css
RUN printf '{"git_sha":"%s","git_dirty":"%s","build_time":"%s"}\n' \
      "$GIT_SHA" "$GIT_DIRTY" "$BUILD_TIME" > /app/build-info.json && \
    chown appuser:appuser /app/build-info.json
RUN find . -name "*.sh" -exec sed -i 's/\r$//' {} + && \
    find . -name "*.py" -exec sed -i 's/\r$//' {} + && \
    chmod +x scripts/cloud-entrypoint.sh && \
    chown -R appuser:appuser /app
USER appuser

EXPOSE 5050

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:${PORT}/health || exit 1

CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT:-5050} --workers 2 --timeout 3600 --access-logfile - --error-logfile - --capture-output dashboard.app:app"]

# ── Target: local-scheduler (WSL2 / Docker Compose local) ────────────────────
FROM agents AS local-scheduler
ENTRYPOINT []
CMD ["python3", "scheduler.py"]

# ── Target: local-dashboard (WSL2 / Docker Compose local) ────────────────────
# Inherits from agents (not dashboard) so Playwright + Chromium are available
# when agents like Cash Management run via the dashboard Run button locally.
FROM agents AS local-dashboard
USER root
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
# Overwrite with the freshly compiled CSS (always in sync with the template)
COPY --from=tailwind-builder --chown=appuser:appuser /build/dashboard/static/tailwind.css dashboard/static/tailwind.css
USER appuser
EXPOSE 5050
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:5050/health || exit 1
ENTRYPOINT []
CMD ["sh", "-c", "python3 dashboard/app.py"]
