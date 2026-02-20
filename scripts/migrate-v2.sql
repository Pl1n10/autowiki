-- ============================================================
-- AutoWiki RAG — Migration: v1 → v2 patches
-- ============================================================
-- Run this ONLY if you already have an existing autowiki database
-- from v1 that needs patching. For fresh installs, init-databases.sql
-- already includes all fixes.
--
-- Usage:
--   docker exec -i autowiki-postgres psql -U autowiki_admin -d autowiki < scripts/migrate-v2.sql
-- ============================================================

\c autowiki

-- Patch 1: Ensure pgcrypto is enabled (provides gen_random_uuid on pg < 14)
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- Patch 4: Unique constraint to prevent duplicate chunks
-- This will fail safely if it already exists
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_chunk_per_version'
    ) THEN
        ALTER TABLE document_chunks
            ADD CONSTRAINT uq_chunk_per_version
            UNIQUE (document_id, doc_version, chunk_index);
        RAISE NOTICE 'Added unique constraint uq_chunk_per_version';
    ELSE
        RAISE NOTICE 'Constraint uq_chunk_per_version already exists, skipping';
    END IF;
END $$;

-- Verify
SELECT 'Extensions:' as info;
SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pgcrypto');

SELECT 'Constraints on document_chunks:' as info;
SELECT conname, contype FROM pg_constraint
WHERE conrelid = 'document_chunks'::regclass;
