-- ============================================================
-- AutoWiki RAG — Database Initialization
-- Creates all required databases and enables pgvector
-- ============================================================

-- Outline database (created by POSTGRES_DB env, but ensure it exists)
SELECT 'CREATE DATABASE outline'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'outline')\gexec

-- Authentik database
SELECT 'CREATE DATABASE authentik'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'authentik')\gexec

-- Open WebUI database
SELECT 'CREATE DATABASE openwebui'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'openwebui')\gexec

-- AutoWiki database (with pgvector)
SELECT 'CREATE DATABASE autowiki'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'autowiki')\gexec

-- Enable extensions in the autowiki database
\c autowiki
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
-- pgcrypto provides gen_random_uuid() needed for UUID primary keys
-- (pg14+ has it in core, but pgcrypto ensures compatibility)

-- Create the chunks table for RAG
CREATE TABLE IF NOT EXISTS document_chunks (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id     TEXT NOT NULL,           -- Outline document ID
    document_title  TEXT NOT NULL,
    document_url    TEXT NOT NULL,
    collection_name TEXT,                     -- Outline collection
    chunk_index     INTEGER NOT NULL,         -- Position in document
    chunk_text      TEXT NOT NULL,
    heading         TEXT,                      -- Nearest heading for anchor
    content_hash    TEXT NOT NULL,             -- SHA256 of chunk_text
    doc_version     INTEGER NOT NULL DEFAULT 1,
    embedding       vector(768),              -- nomic-embed-text dimension
    metadata        JSONB DEFAULT '{}',
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW()
);

-- Indexes for efficient queries
CREATE INDEX IF NOT EXISTS idx_chunks_document_id ON document_chunks(document_id);
CREATE INDEX IF NOT EXISTS idx_chunks_content_hash ON document_chunks(content_hash);
CREATE INDEX IF NOT EXISTS idx_chunks_updated_at ON document_chunks(updated_at);

-- HNSW index for fast similarity search (pgvector)
CREATE INDEX IF NOT EXISTS idx_chunks_embedding ON document_chunks
    USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Track indexing jobs
CREATE TABLE IF NOT EXISTS indexing_log (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id     TEXT NOT NULL,
    event_type      TEXT NOT NULL,          -- 'created', 'updated', 'deleted'
    status          TEXT NOT NULL DEFAULT 'pending',  -- 'pending', 'processing', 'done', 'error'
    error_message   TEXT,
    chunks_created  INTEGER DEFAULT 0,
    chunks_deleted  INTEGER DEFAULT 0,
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_indexing_log_status ON indexing_log(status);

-- Unique constraint: prevent duplicate chunks per document version
ALTER TABLE document_chunks
    ADD CONSTRAINT uq_chunk_per_version UNIQUE (document_id, doc_version, chunk_index);
