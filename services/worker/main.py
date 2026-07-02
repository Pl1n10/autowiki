"""AutoWiki Worker — FastAPI application.

Endpoints:
  POST /api/generate-wiki    — Generate wiki page from conversation (Phase 1)
  POST /api/webhook/outline  — Receive Outline webhooks for reindexing (Phase 2)
  POST /api/retrieve         — RAG retrieval with citations (Phase 3)
  POST /api/reindex          — Trigger full reindex of all documents
  GET  /api/health           — Health check
  GET  /api/stats            — Indexing statistics
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Header, BackgroundTasks, Depends
from pydantic import BaseModel
from typing import Optional

from config import get_settings, REQUIRED_EMBEDDING_DIMENSIONS
from wiki_generator import generate_wiki_page
from indexer import DocumentIndexer
from retrieval import RetrievalService
from embeddings import EmbeddingService

# Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

settings = get_settings()


async def periodic_reindex():
    """Scheduled full reindex — safety net for missed Outline webhooks.

    Sleeps first so restarts don't trigger a reindex storm. Both uvicorn
    worker processes run this loop; the advisory lock in reindex_all()
    makes the loser a no-op. A failed cycle is logged and the loop continues.
    """
    interval_seconds = settings.reindex_interval_hours * 3600
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            indexer = DocumentIndexer()
            result = await indexer.reindex_all(trigger="scheduled")
            logger.info(f"Scheduled reindex finished: {result}")
        except Exception as e:
            logger.error(f"Scheduled reindex failed: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: validate config and ensure embedding model is pulled."""
    logger.info("AutoWiki Worker starting...")

    # Fail-fast: validate embedding dimensions at startup
    if settings.embedding_dimensions != REQUIRED_EMBEDDING_DIMENSIONS:
        raise RuntimeError(
            f"EMBEDDING_DIMENSIONS={settings.embedding_dimensions} but DB schema "
            f"requires {REQUIRED_EMBEDDING_DIMENSIONS}. Fix .env and restart."
        )
    logger.info(f"Embedding dimensions: {settings.embedding_dimensions} ✓")

    try:
        embedder = EmbeddingService()
        await embedder.ensure_model()
        logger.info("Embedding model ready")
    except Exception as e:
        logger.warning(f"Could not pre-pull embedding model: {e} (will retry on first use)")

    reindex_task = None
    if settings.reindex_interval_hours > 0:
        logger.info(f"Scheduled reindex enabled: every {settings.reindex_interval_hours}h")
        reindex_task = asyncio.create_task(periodic_reindex())
    else:
        logger.info("Scheduled reindex disabled (REINDEX_INTERVAL_HOURS=0)")

    yield

    if reindex_task:
        reindex_task.cancel()
        try:
            await reindex_task
        except asyncio.CancelledError:
            pass
    logger.info("AutoWiki Worker shutting down")


app = FastAPI(
    title="AutoWiki Worker",
    description="Backend service for AutoWiki RAG system",
    version="0.3.0",
    lifespan=lifespan,
)


# ========== Auth Helpers ==========


def verify_secret(authorization: Optional[str] = Header(None)):
    """Shared-secret auth for internal API calls (generate-wiki, retrieve, reindex)."""
    if not settings.worker_secret:
        return  # No auth configured (dev mode)
    expected = f"Bearer {settings.worker_secret}"
    if authorization != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")


def verify_webhook_secret(authorization: Optional[str] = Header(None)):
    """Separate auth for Outline webhooks.

    Uses WEBHOOK_SECRET env var. For MVP this is Docker-internal only,
    but the token prevents accidental or malicious triggers.

    To expose the webhook externally later:
      1. Set a strong WEBHOOK_SECRET
      2. Add a Cloudflare Tunnel route for api.yourdomain.com/api/webhook/outline
      3. Configure Outline's webhook URL to the external domain
      4. Optionally add IP allowlisting in Caddy
    """
    if not settings.webhook_secret:
        return  # No auth configured (internal Docker network only)
    expected = f"Bearer {settings.webhook_secret}"
    if authorization != expected:
        raise HTTPException(
            status_code=401,
            detail="Invalid webhook authorization. Set Authorization: Bearer <WEBHOOK_SECRET>",
        )


# ========== Request/Response Models ==========


class GenerateWikiRequest(BaseModel):
    conversation: str
    title_hint: str = ""
    collection_name: str = "AutoWiki"


class GenerateWikiResponse(BaseModel):
    url: str
    title: str
    document_id: str
    status: str
    action: str = "created"  # "created" | "updated"
    match_score: Optional[float] = None
    merge_mode: Optional[str] = None  # "llm" | "append" when action == "updated"


class RetrieveRequest(BaseModel):
    query: str
    top_k: int = 5
    collection_filter: Optional[str] = None


class RetrieveResponse(BaseModel):
    context: str
    sources: list[dict]
    query: str


class OutlineWebhookPayload(BaseModel):
    """Outline webhook payload (simplified).

    Outline sends:
    {
      "id": "event-uuid",
      "actorId": "user-uuid",
      "webhookSubscriptionId": "sub-uuid",
      "event": "documents.update",
      "payload": {
        "id": "document-uuid",
        "model": { ... full document ... }
      }
    }
    """
    id: Optional[str] = None
    event: str = ""
    payload: dict = {}


# ========== Endpoints ==========


@app.get("/api/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/api/stats")
async def stats():
    """Return indexing statistics."""
    from sqlalchemy import select, func
    from database import DocumentChunk, IndexingLog, async_session

    async with async_session() as session:
        # Count chunks
        result = await session.execute(select(func.count(DocumentChunk.id)))
        total_chunks = result.scalar() or 0

        # Count unique documents
        result = await session.execute(
            select(func.count(func.distinct(DocumentChunk.document_id)))
        )
        total_documents = result.scalar() or 0

        # Recent indexing jobs
        result = await session.execute(
            select(IndexingLog)
            .order_by(IndexingLog.created_at.desc())
            .limit(10)
        )
        recent_jobs = [
            {
                "document_id": log.document_id,
                "event_type": log.event_type,
                "status": log.status,
                "chunks_created": log.chunks_created,
                "chunks_deleted": log.chunks_deleted,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in result.scalars().all()
        ]

    return {
        "total_chunks": total_chunks,
        "total_documents": total_documents,
        "recent_jobs": recent_jobs,
    }


# ========== Phase 1: Generate Wiki Page ==========


@app.post("/api/generate-wiki", response_model=GenerateWikiResponse)
async def api_generate_wiki(
    request: GenerateWikiRequest,
    authorization: Optional[str] = Header(None),
):
    """Generate a structured wiki page from a conversation."""
    verify_secret(authorization)

    if not request.conversation.strip():
        raise HTTPException(status_code=400, detail="Conversation text is required")

    if len(request.conversation) > 100_000:
        raise HTTPException(status_code=400, detail="Conversation too long (max 100k chars)")

    try:
        result = await generate_wiki_page(
            conversation=request.conversation,
            title_hint=request.title_hint,
            collection_name=request.collection_name,
        )
        return GenerateWikiResponse(**result)
    except Exception as e:
        logger.error(f"Wiki generation failed: {e}")
        raise HTTPException(status_code=500, detail=f"Generation failed: {str(e)}")


# ========== Phase 2: Webhook + Indexing ==========


# Map Outline webhook events to our event types
OUTLINE_EVENT_MAP = {
    "documents.create": "created",
    "documents.update": "updated",
    "documents.publish": "updated",
    "documents.delete": "deleted",
    "documents.archive": "deleted",
}


@app.post("/api/webhook/outline")
async def webhook_outline(
    payload: OutlineWebhookPayload,
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(None),
):
    """Receive Outline webhook events and trigger reindexing.

    Protected by WEBHOOK_SECRET (separate from WORKER_SECRET).
    For MVP: Docker-internal only, token is optional safety net.
    """
    verify_webhook_secret(authorization)
    event = payload.event
    if event not in OUTLINE_EVENT_MAP:
        logger.debug(f"Ignoring unhandled Outline event: {event}")
        return {"status": "ignored", "event": event}

    document_id = payload.payload.get("id")
    if not document_id:
        # Try nested model
        model = payload.payload.get("model", {})
        document_id = model.get("id")

    if not document_id:
        raise HTTPException(status_code=400, detail="No document ID in webhook payload")

    event_type = OUTLINE_EVENT_MAP[event]
    logger.info(f"Webhook: {event} → {event_type} for document {document_id}")

    # Index in background to return quickly
    indexer = DocumentIndexer()
    background_tasks.add_task(indexer.index_document, document_id, event_type)

    return {
        "status": "accepted",
        "event": event,
        "document_id": document_id,
        "action": event_type,
    }


@app.post("/api/reindex")
async def api_reindex(
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(None),
):
    """Trigger a full reindex of all Outline documents."""
    verify_secret(authorization)

    indexer = DocumentIndexer()
    background_tasks.add_task(indexer.reindex_all)

    return {"status": "reindex_started"}


# ========== Phase 3: RAG Retrieval ==========


@app.post("/api/retrieve", response_model=RetrieveResponse)
async def api_retrieve(
    request: RetrieveRequest,
    authorization: Optional[str] = Header(None),
):
    """Retrieve relevant context from the knowledge base."""
    verify_secret(authorization)

    if not request.query.strip():
        raise HTTPException(status_code=400, detail="Query is required")

    retriever = RetrievalService()
    results = await retriever.retrieve(
        query=request.query,
        top_k=request.top_k,
        collection_filter=request.collection_filter,
    )

    context = retriever.format_context(results)
    sources = [
        {
            "title": r.document_title,
            "url": r.document_url,
            "heading": r.heading,
            "score": round(r.score, 3),
            "citation": r.citation,
            "excerpt": r.chunk_text[:200] + "..." if len(r.chunk_text) > 200 else r.chunk_text,
        }
        for r in results
    ]

    return RetrieveResponse(
        context=context,
        sources=sources,
        query=request.query,
    )
