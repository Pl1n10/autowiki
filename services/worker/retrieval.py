"""AutoWiki Worker — RAG retrieval with citations.

Retrieves relevant chunks from pgvector and formats them
with citation metadata (Outline page URL + section anchor).
"""

import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from database import async_session
from embeddings import EmbeddingService
from config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)


@dataclass
class RetrievalResult:
    chunk_text: str
    document_id: str
    document_title: str
    document_url: str
    heading: str
    collection_name: str
    score: float  # cosine similarity
    chunk_index: int

    @property
    def citation(self) -> str:
        """Format a citation string with URL and optional anchor."""
        anchor = ""
        if self.heading:
            # Convert heading to URL anchor (Outline uses kebab-case)
            slug = self.heading.lower().strip()
            slug = slug.replace(" ", "-")
            # Remove non-alphanumeric except hyphens
            slug = "".join(c for c in slug if c.isalnum() or c == "-")
            anchor = f"#{slug}"
        return f"[{self.document_title} > {self.heading or 'Document'}]({self.document_url}{anchor})"


class RetrievalService:
    """Retrieve relevant context from pgvector with citations."""

    def __init__(self):
        self.embedder = EmbeddingService()

    async def retrieve(
        self,
        query: str,
        top_k: int = None,
        score_threshold: float = None,
        collection_filter: Optional[str] = None,
    ) -> list[RetrievalResult]:
        """Retrieve relevant chunks for a query.

        Args:
            query: The user's question or search query.
            top_k: Number of results to return.
            score_threshold: Minimum cosine similarity score.
            collection_filter: Optional Outline collection name to filter by.

        Returns:
            List of RetrievalResult objects sorted by relevance.
        """
        top_k = top_k or settings.retrieval_top_k
        score_threshold = score_threshold or settings.retrieval_score_threshold

        # Embed the query
        query_embedding = await self.embedder.embed_query(query)

        # Query pgvector
        async with async_session() as session:
            # pgvector cosine distance: 1 - cosine_similarity
            # So we compute (1 - distance) as score
            sql = text("""
                SELECT
                    chunk_text,
                    document_id,
                    document_title,
                    document_url,
                    heading,
                    collection_name,
                    chunk_index,
                    1 - (embedding <=> :embedding::vector) as score
                FROM document_chunks
                WHERE 1=1
                    {collection_filter}
                ORDER BY embedding <=> :embedding::vector
                LIMIT :limit
            """.format(
                collection_filter=(
                    "AND collection_name = :collection" if collection_filter else ""
                )
            ))

            params = {
                "embedding": str(query_embedding),
                "limit": top_k * 2,  # Fetch extra, filter by threshold after
            }
            if collection_filter:
                params["collection"] = collection_filter

            result = await session.execute(sql, params)
            rows = result.fetchall()

        # Filter by score threshold and convert to results
        results = []
        for row in rows:
            score = float(row.score)
            if score >= score_threshold:
                results.append(
                    RetrievalResult(
                        chunk_text=row.chunk_text,
                        document_id=row.document_id,
                        document_title=row.document_title,
                        document_url=row.document_url,
                        heading=row.heading or "",
                        collection_name=row.collection_name or "",
                        score=score,
                        chunk_index=row.chunk_index,
                    )
                )

        # Deduplicate by document + heading (keep highest score)
        seen = set()
        deduplicated = []
        for r in results:
            key = (r.document_url, r.heading, r.chunk_index)
            if key not in seen:
                seen.add(key)
                deduplicated.append(r)

        return deduplicated[:top_k]

    def format_context(self, results: list[RetrievalResult]) -> str:
        """Format retrieval results as context for the LLM prompt.

        Returns a string with numbered sources and citations.
        """
        if not results:
            return ""

        parts = ["## Relevant Knowledge Base Context\n"]
        for i, r in enumerate(results, 1):
            parts.append(
                f"**Source [{i}]** — {r.citation} (relevance: {r.score:.2f})\n"
                f"```\n{r.chunk_text}\n```\n"
            )

        parts.append(
            "\n**Instructions**: Use the above context to answer the question. "
            "Cite sources using [Source N] notation when referencing specific information. "
            "If the context doesn't contain relevant information, say so and answer from "
            "your general knowledge."
        )

        return "\n".join(parts)
