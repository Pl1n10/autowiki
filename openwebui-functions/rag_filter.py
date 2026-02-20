"""
title: AutoWiki RAG
description: Automatically retrieves relevant context from the AutoWiki knowledge base and injects it into the conversation with citations.
author: AutoWiki RAG
version: 0.1.0
"""

import json
import httpx
from typing import Optional
from pydantic import BaseModel, Field


class Filter:
    """Open WebUI Filter: RAG retrieval from AutoWiki knowledge base.

    This filter intercepts user messages, queries the AutoWiki worker
    for relevant context, and injects it into the system prompt with
    citation references.
    """

    class Valves(BaseModel):
        """Configuration (set in Open WebUI Admin → Functions → Valves)."""
        worker_api_url: str = Field(
            default="http://autowiki-worker:8000",
            description="AutoWiki Worker API base URL"
        )
        worker_secret: str = Field(
            default="",
            description="Shared secret for worker API authentication"
        )
        enabled: bool = Field(
            default=True,
            description="Enable/disable RAG retrieval"
        )
        top_k: int = Field(
            default=5,
            description="Number of chunks to retrieve"
        )
        min_query_length: int = Field(
            default=10,
            description="Minimum query length to trigger RAG (skip greetings etc.)"
        )
        collection_filter: str = Field(
            default="",
            description="Optional: only search within a specific Outline collection"
        )

    def __init__(self):
        self.valves = self.Valves()

    async def inlet(self, body: dict, __user__: Optional[dict] = None) -> dict:
        """Pre-process: intercept user message and inject RAG context.

        This runs BEFORE the message is sent to the LLM.
        """
        if not self.valves.enabled:
            return body

        messages = body.get("messages", [])
        if not messages:
            return body

        # Get the latest user message
        last_message = messages[-1]
        if last_message.get("role") != "user":
            return body

        query = last_message.get("content", "")
        if isinstance(query, list):
            # Multi-part message, extract text
            text_parts = [p.get("text", "") for p in query if p.get("type") == "text"]
            query = " ".join(text_parts)

        # Skip short queries (greetings, etc.)
        if len(query.strip()) < self.valves.min_query_length:
            return body

        # Query the worker for relevant context
        try:
            context, sources = await self._retrieve_context(query)
        except Exception as e:
            # Don't block the conversation if RAG fails
            print(f"[AutoWiki RAG] Retrieval failed: {e}")
            return body

        if not context:
            return body

        # Inject context into system message
        rag_system_addition = (
            "\n\n--- BEGIN KNOWLEDGE BASE CONTEXT ---\n"
            f"{context}\n"
            "--- END KNOWLEDGE BASE CONTEXT ---\n"
        )

        # Find or create system message
        if messages and messages[0].get("role") == "system":
            messages[0]["content"] += rag_system_addition
        else:
            messages.insert(0, {
                "role": "system",
                "content": (
                    "You have access to a knowledge base of troubleshooting documentation. "
                    "When relevant context is provided below, use it to answer the question "
                    "and cite your sources using [Source N] notation.\n"
                    + rag_system_addition
                ),
            })

        body["messages"] = messages
        return body

    async def outlet(self, body: dict, __user__: Optional[dict] = None) -> dict:
        """Post-process: pass through (could add source links to response)."""
        return body

    async def _retrieve_context(self, query: str) -> tuple[str, list[dict]]:
        """Call the worker API to retrieve relevant context."""
        headers = {"Content-Type": "application/json"}
        if self.valves.worker_secret:
            headers["Authorization"] = f"Bearer {self.valves.worker_secret}"

        payload = {
            "query": query,
            "top_k": self.valves.top_k,
        }
        if self.valves.collection_filter:
            payload["collection_filter"] = self.valves.collection_filter

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{self.valves.worker_api_url}/api/retrieve",
                headers=headers,
                json=payload,
            )
            response.raise_for_status()
            data = response.json()

        return data.get("context", ""), data.get("sources", [])
