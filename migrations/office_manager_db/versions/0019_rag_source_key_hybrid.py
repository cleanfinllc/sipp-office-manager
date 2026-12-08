"""rag_documents — an idempotency key, a text index, and HNSW.

Revision ID: 0019_rag_source_key_hybrid
Revises: 0018_entity_calendar_status

``PGVectorStore.upsert`` was a plain ``INSERT``, so every re-index appended
another copy of every document: production held 3,128 ``om_incident`` rows for
335 tickets. Retrieval then returned the same document many times in one
result set, crowding out the rest of the corpus.

This adds:

* ``source_key`` — the identity of the SOURCE row (``incident:<id>``,
  ``vendor:<name>``), so an upsert can be an upsert.
* ``content_sha256`` — the hash of the text that produced the stored
  embedding, so unchanged content skips the embedding call entirely.
* a FULL unique index on ``(doc_type, source_key)``. NULL keys do not conflict
  in Postgres, so legacy un-keyed rows (routing examples, learning docs) are
  unaffected, and ``ON CONFLICT (doc_type, source_key)`` has a real arbiter
  (``tests/unit/test_on_conflict_has_unique_index.py``).
* ``tsv`` — a generated tsvector over ``content`` plus a GIN index, so hybrid
  retrieval can rank keyword matches without a sequential scan.
* HNSW in place of IVFFlat (pgvector >= 0.5; Cloud SQL ships 0.8.x). IVFFlat
  needs training data and a ``lists`` guess; HNSW needs neither and holds up
  on a corpus this size.

The duplicate cleanup is part of the migration because the unique index cannot
be created over them. These rows are DERIVED — they are re-embeddable from
``om_db.incident_tracker`` and ``ap_db.invoices`` at any time — so keeping the
newest row per key is lossless. The downgrade reverses the schema, not the
dedup: the deleted rows were duplicates.

Additive and idempotent; mirrored in ``db/schema_postgres.sql`` and
``db/schema/schema_office_manager_db.sql``.
"""
from alembic import op

revision = "0019_rag_source_key_hybrid"
down_revision = "0018_entity_calendar_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE rag_documents ADD COLUMN IF NOT EXISTS source_key TEXT;")
    op.execute("ALTER TABLE rag_documents ADD COLUMN IF NOT EXISTS content_sha256 TEXT;")

    # Backfill from the metadata the indexer already writes.
    op.execute("""
        UPDATE rag_documents
           SET source_key = 'incident:' || (metadata->>'incident_id')
         WHERE doc_type = 'om_incident'
           AND source_key IS NULL
           AND metadata->>'incident_id' IS NOT NULL
           AND metadata->>'incident_id' <> '';
    """)
    op.execute("""
        UPDATE rag_documents
           SET source_key = 'vendor:' || (metadata->>'vendor_name')
         WHERE doc_type = 'vendor_kb'
           AND source_key IS NULL
           AND metadata->>'vendor_name' IS NOT NULL
           AND metadata->>'vendor_name' <> '';
    """)

    # Keep the newest row per (doc_type, source_key); the older duplicates are
    # re-embeddable derivatives of source tables.
    op.execute("""
        DELETE FROM rag_documents d
         USING rag_documents keep
         WHERE d.source_key IS NOT NULL
           AND d.doc_type = keep.doc_type
           AND d.source_key = keep.source_key
           AND d.id < keep.id;
    """)

    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS rag_documents_type_source_key_uidx
            ON rag_documents (doc_type, source_key);
    """)

    op.execute("""
        ALTER TABLE rag_documents
          ADD COLUMN IF NOT EXISTS tsv tsvector
          GENERATED ALWAYS AS (to_tsvector('english', content)) STORED;
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS rag_tsv_idx ON rag_documents USING gin (tsv);
    """)

    # HNSW replaces IVFFlat. Only when pgvector is installed (a host without it
    # never had the column type to begin with, so this is belt-and-braces).
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
                EXECUTE 'DROP INDEX IF EXISTS rag_emb_idx';
                EXECUTE 'CREATE INDEX IF NOT EXISTS rag_emb_hnsw_idx
                         ON rag_documents USING hnsw (embedding vector_cosine_ops)';
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
                EXECUTE 'DROP INDEX IF EXISTS rag_emb_hnsw_idx';
                EXECUTE 'CREATE INDEX IF NOT EXISTS rag_emb_idx
                         ON rag_documents USING ivfflat (embedding vector_cosine_ops)
                         WITH (lists = 50)';
            END IF;
        END $$;
    """)
    op.execute("DROP INDEX IF EXISTS rag_tsv_idx;")
    op.execute("ALTER TABLE rag_documents DROP COLUMN IF EXISTS tsv;")
    op.execute("DROP INDEX IF EXISTS rag_documents_type_source_key_uidx;")
    op.execute("ALTER TABLE rag_documents DROP COLUMN IF EXISTS content_sha256;")
    op.execute("ALTER TABLE rag_documents DROP COLUMN IF EXISTS source_key;")
