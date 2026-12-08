"""Asset Terms AI Ingestion — document registry, extractions, field proposals.

Revision ID: 0008_asset_terms_ingestion
Revises: 0007_rename_project_co

The guarded finance-table reconciliation (ADD COLUMN IF NOT EXISTS on
sale_leasebacks / tax_equity_partnerships / debt_instruments) lives in the
finance_db migration chain (0004_asset_terms_reconcile) because each Alembic
environment targets its own database.

IDEMPOTENT (0009 style): every DDL statement uses IF NOT EXISTS so the
migration is a no-op on a database that already holds the tables. This is
required because the live database had the tables applied via the canonical
schema file while ``alembic_version`` sat at 0007 — running ``upgrade head``
with the original ``op.create_table`` aborted the whole chain.
"""
from alembic import op

revision = "0008_asset_terms_ingestion"
down_revision = "0007_rename_project_co"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── Document registry ─────────────────────────────────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS asset_terms_documents (
            id            SERIAL PRIMARY KEY,
            project_co    TEXT NOT NULL,
            category      TEXT NOT NULL,                       -- ppa | lease | financing
            source        TEXT NOT NULL DEFAULT 'drive',       -- drive | upload
            filename      TEXT NOT NULL,
            mime_type     TEXT,
            size_bytes    BIGINT,
            sha256        TEXT,
            stored_path   TEXT,                                -- provider-relative (Drive)
            drive_id      TEXT,                                -- Drive file id (provenance)
            page_count    INTEGER,
            doc_type      TEXT,                                -- ppa | land_lease | sale_leaseback | debt | tax_equity
            status        TEXT NOT NULL DEFAULT 'uploaded',
            error_msg     TEXT,
            uploaded_by   TEXT,
            uploaded_at   TIMESTAMPTZ DEFAULT NOW(),
            reviewed_at   TIMESTAMPTZ,
            applied_at    TIMESTAMPTZ
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_terms_doc_co_status
            ON asset_terms_documents (project_co, status)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_terms_doc_sha
            ON asset_terms_documents (sha256)
    """)

    # ── Extractions (per-document AI output) ──────────────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS asset_terms_extractions (
            id            SERIAL PRIMARY KEY,
            document_id   INTEGER NOT NULL
                          REFERENCES asset_terms_documents(id) ON DELETE CASCADE,
            extractor     TEXT NOT NULL,                       -- gemini (both passes use Gemini)
            model         TEXT,                                -- gemini-2.5-flash | gemini-2.5-pro
            pass_no       INTEGER DEFAULT 1,
            raw_json      TEXT,                                -- full JSON payload (extract/reconcile output)
            field_count   INTEGER,
            avg_confidence DOUBLE PRECISION,
            conflicts     INTEGER DEFAULT 0,
            status        TEXT NOT NULL DEFAULT 'extracting',
            created_at    TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_terms_ext_doc
            ON asset_terms_extractions (document_id)
    """)

    # ── Field proposals (the human review queue) ──────────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS asset_terms_field_proposals (
            id              SERIAL PRIMARY KEY,
            document_id     INTEGER NOT NULL
                            REFERENCES asset_terms_documents(id) ON DELETE CASCADE,
            extraction_id   INTEGER
                            REFERENCES asset_terms_extractions(id) ON DELETE SET NULL,
            project_co      TEXT NOT NULL,
            section         TEXT NOT NULL,                     -- ppa.rate | lease.rent | debt.index | te.basis ...
            target_table    TEXT NOT NULL,
            target_key      TEXT NOT NULL,                     -- natural key for upsert/update resolution
            field_name      TEXT NOT NULL,
            proposed_value  TEXT,
            current_value   TEXT,
            confidence      DOUBLE PRECISION,
            page_ref        TEXT,                              -- "§3.2 · p.7"
            source_quote    TEXT,
            status          TEXT NOT NULL DEFAULT 'pending',
            reviewed_by     TEXT,
            reviewed_at     TIMESTAMPTZ,
            applied_at      TIMESTAMPTZ,
            notes           TEXT
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_terms_prop_co_status
            ON asset_terms_field_proposals (project_co, status)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_terms_prop_doc
            ON asset_terms_field_proposals (document_id)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS asset_terms_field_proposals")
    op.execute("DROP TABLE IF EXISTS asset_terms_extractions")
    op.execute("DROP TABLE IF EXISTS asset_terms_documents")