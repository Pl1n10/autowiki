"""AutoWiki Worker — Document indexer.

Handles the full pipeline:
  1. Fetch document from Outline
  2. Chunk the markdown content
  3. Generate embeddings
  4. Upsert into pgvector (dedup + version management)
  5. Delete stale chunks from previous versions
"""

import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select, delete, func, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert as pg_insert

from database import DocumentChunk, IndexingLog, async_session, engine
from outline_client import OutlineClient
from chunking import chunk_document, Chunk
from embeddings import EmbeddingService

logger = logging.getLogger(__name__)

# Batch size for embedding calls (avoid OOM on large docs)
EMBEDDING_BATCH_SIZE = 32

# Page size for listing documents during full reindex
REINDEX_PAGE_SIZE = 100

# Advisory lock key: uvicorn runs 2 worker processes, and a manual reindex
# can race the scheduled one — an in-process lock is not enough.
REINDEX_LOCK_KEY = "autowiki:reindex_all"

# Synthetic document_id for aggregate reindex entries in indexing_log
REINDEX_LOG_DOCUMENT_ID = "__reindex_all__"


class DocumentIndexer:
    """Index Outline documents into pgvector."""

    def __init__(self):
        self.outline = OutlineClient()
        self.embedder = EmbeddingService()

    async def index_document(self, document_id: str, event_type: str = "updated") -> dict:
        """Full indexing pipeline for a single document.

        Returns summary dict with counts.
        """
        async with async_session() as session:
            # Create log entry
            log = IndexingLog(
                document_id=document_id,
                event_type=event_type,
                status="processing",
                started_at=datetime.now(timezone.utc),
            )
            session.add(log)
            await session.commit()

            try:
                result = await self._do_index(session, document_id, event_type)
                log.status = "done"
                log.chunks_created = result["chunks_created"]
                log.chunks_deleted = result["chunks_deleted"]
                log.completed_at = datetime.now(timezone.utc)
                await session.commit()
                return result
            except Exception as e:
                log.status = "error"
                log.error_message = str(e)[:1000]
                log.completed_at = datetime.now(timezone.utc)
                await session.commit()
                logger.error(f"Indexing failed for {document_id}: {e}")
                raise

    async def _do_index(
        self, session: AsyncSession, document_id: str, event_type: str
    ) -> dict:
        """Core indexing logic."""
        # Handle deletion
        if event_type == "deleted":
            deleted = await self._delete_document_chunks(session, document_id)
            return {"chunks_created": 0, "chunks_deleted": deleted}

        # Fetch document from Outline
        doc = await self.outline.get_document(document_id)
        title = doc.get("title", "Untitled")
        markdown = doc.get("text", "")
        doc_url = self.outline.get_document_url(doc)
        collection_name = ""

        # Get collection name if available
        if doc.get("collectionId"):
            try:
                collections = await self.outline.list_collections()
                for c in collections:
                    if c["id"] == doc["collectionId"]:
                        collection_name = c["name"]
                        break
            except Exception:
                pass

        if not markdown.strip():
            logger.warning(f"Document {document_id} has no content, skipping")
            deleted = await self._delete_document_chunks(session, document_id)
            return {"chunks_created": 0, "chunks_deleted": deleted}

        # Get current version number
        current_version = await self._get_current_version(session, document_id)
        new_version = current_version + 1

        # Chunk the document
        chunks = chunk_document(title, markdown)
        logger.info(f"Document '{title}' split into {len(chunks)} chunks")

        # Check which chunks are actually new/changed
        existing_hashes = await self._get_existing_hashes(session, document_id)
        new_chunk_hashes = {c.content_hash for c in chunks}

        # Determine what to create and what to delete
        hashes_to_keep = existing_hashes & new_chunk_hashes
        hashes_to_delete = existing_hashes - new_chunk_hashes
        chunks_to_embed = [c for c in chunks if c.content_hash not in hashes_to_keep]

        logger.info(
            f"Chunks: {len(chunks_to_embed)} new/changed, "
            f"{len(hashes_to_keep)} unchanged, {len(hashes_to_delete)} stale"
        )

        # Delete stale chunks
        if hashes_to_delete:
            await self._delete_chunks_by_hash(session, document_id, hashes_to_delete)

        # Update version on kept chunks
        if hashes_to_keep:
            await self._update_chunk_versions(
                session, document_id, hashes_to_keep, new_version
            )

        # Generate embeddings and insert new chunks
        chunks_created = 0
        if chunks_to_embed:
            chunks_created = await self._embed_and_store(
                session,
                chunks_to_embed,
                document_id=document_id,
                document_title=title,
                document_url=doc_url,
                collection_name=collection_name,
                version=new_version,
            )

        await session.commit()

        return {
            "chunks_created": chunks_created,
            "chunks_deleted": len(hashes_to_delete),
            "chunks_unchanged": len(hashes_to_keep),
            "total_chunks": len(chunks),
            "version": new_version,
        }

    async def _embed_and_store(
        self,
        session: AsyncSession,
        chunks: list[Chunk],
        document_id: str,
        document_title: str,
        document_url: str,
        collection_name: str,
        version: int,
    ) -> int:
        """Generate embeddings in batches and store chunks."""
        stored = 0

        for i in range(0, len(chunks), EMBEDDING_BATCH_SIZE):
            batch = chunks[i : i + EMBEDDING_BATCH_SIZE]
            texts = [c.text for c in batch]

            # Generate embeddings
            embeddings = await self.embedder.embed_texts(texts)

            # Store each chunk
            for chunk, embedding in zip(batch, embeddings):
                db_chunk = DocumentChunk(
                    document_id=document_id,
                    document_title=document_title,
                    document_url=document_url,
                    collection_name=collection_name,
                    chunk_index=chunk.chunk_index,
                    chunk_text=chunk.text,
                    heading=chunk.heading,
                    content_hash=chunk.content_hash,
                    doc_version=version,
                    embedding=embedding,
                    metadata_={
                        "token_count": chunk.token_count,
                        "heading": chunk.heading,
                    },
                )
                session.add(db_chunk)
                stored += 1

        return stored

    async def _get_current_version(
        self, session: AsyncSession, document_id: str
    ) -> int:
        """Get the highest version number for a document."""
        result = await session.execute(
            select(func.max(DocumentChunk.doc_version)).where(
                DocumentChunk.document_id == document_id
            )
        )
        version = result.scalar()
        return version or 0

    async def _get_existing_hashes(
        self, session: AsyncSession, document_id: str
    ) -> set:
        """Get all content hashes for existing chunks of a document."""
        result = await session.execute(
            select(DocumentChunk.content_hash).where(
                DocumentChunk.document_id == document_id
            )
        )
        return {row[0] for row in result.all()}

    async def _delete_document_chunks(
        self, session: AsyncSession, document_id: str
    ) -> int:
        """Delete all chunks for a document."""
        result = await session.execute(
            delete(DocumentChunk).where(
                DocumentChunk.document_id == document_id
            )
        )
        return result.rowcount

    async def _delete_chunks_by_hash(
        self, session: AsyncSession, document_id: str, hashes: set
    ) -> int:
        """Delete specific chunks by content hash."""
        result = await session.execute(
            delete(DocumentChunk).where(
                DocumentChunk.document_id == document_id,
                DocumentChunk.content_hash.in_(hashes),
            )
        )
        return result.rowcount

    async def _update_chunk_versions(
        self,
        session: AsyncSession,
        document_id: str,
        hashes: set,
        new_version: int,
    ):
        """Update version number on unchanged chunks."""
        from sqlalchemy import update

        await session.execute(
            update(DocumentChunk)
            .where(
                DocumentChunk.document_id == document_id,
                DocumentChunk.content_hash.in_(hashes),
            )
            .values(doc_version=new_version, updated_at=datetime.now(timezone.utc))
        )

    async def reindex_all(self, trigger: str = "manual") -> dict:
        """Reindex all documents from Outline. Useful for initial setup.

        Guarded by a session-scoped Postgres advisory lock so overlapping
        runs (scheduled vs manual, or the two uvicorn worker processes)
        skip instead of double-indexing. The lock must be acquired and
        released on the same held connection.
        """
        async with engine.connect() as conn:
            got = (
                await conn.execute(
                    text("SELECT pg_try_advisory_lock(hashtext(:key)::bigint)"),
                    {"key": REINDEX_LOCK_KEY},
                )
            ).scalar()
            if not got:
                logger.info("Reindex already running elsewhere, skipping")
                # Make the skip visible in /api/stats — a manual reindex
                # swallowed by the lock must not look like a started run.
                now = datetime.now(timezone.utc)
                async with async_session() as session:
                    session.add(
                        IndexingLog(
                            document_id=REINDEX_LOG_DOCUMENT_ID,
                            event_type=trigger,
                            status="skipped",
                            started_at=now,
                            completed_at=now,
                        )
                    )
                    await session.commit()
                return {"status": "skipped_already_running"}
            try:
                return await self._do_reindex_all(trigger)
            finally:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:key)::bigint)"),
                    {"key": REINDEX_LOCK_KEY},
                )

    async def _do_reindex_all(self, trigger: str) -> dict:
        """Paginate through all Outline documents and reindex each one."""
        logger.info(f"Starting full reindex of all Outline documents (trigger={trigger})...")

        # Aggregate log entry so scheduled runs show up in /api/stats
        async with async_session() as session:
            agg_log = IndexingLog(
                document_id=REINDEX_LOG_DOCUMENT_ID,
                event_type=trigger,
                status="processing",
                started_at=datetime.now(timezone.utc),
            )
            session.add(agg_log)
            await session.commit()
            agg_log_id = agg_log.id

        results = {"total": 0, "success": 0, "failed": 0}
        chunks_created = 0
        chunks_deleted = 0
        error_message = None

        try:
            offset = 0
            while True:
                documents = await self.outline.list_documents(
                    offset=offset, limit=REINDEX_PAGE_SIZE
                )
                if not documents:
                    break
                for doc in documents:
                    results["total"] += 1
                    try:
                        r = await self.index_document(doc["id"], event_type="reindex")
                        chunks_created += r.get("chunks_created", 0)
                        chunks_deleted += r.get("chunks_deleted", 0)
                        results["success"] += 1
                        logger.info(f"Reindexed: {doc.get('title', doc['id'])}")
                    except Exception as e:
                        results["failed"] += 1
                        logger.error(f"Failed to reindex {doc['id']}: {e}")
                if len(documents) < REINDEX_PAGE_SIZE:
                    break
                offset += REINDEX_PAGE_SIZE
            status = "done" if results["failed"] == 0 else "partial"
        except Exception as e:
            status = "error"
            error_message = str(e)[:1000]
            logger.error(f"Full reindex aborted: {e}")

        async with async_session() as session:
            agg_log = await session.get(IndexingLog, agg_log_id)
            if agg_log:
                agg_log.status = status
                agg_log.chunks_created = chunks_created
                agg_log.chunks_deleted = chunks_deleted
                agg_log.error_message = error_message
                agg_log.completed_at = datetime.now(timezone.utc)
                await session.commit()

        logger.info(f"Reindex complete: {results}")
        return {**results, "status": status}
