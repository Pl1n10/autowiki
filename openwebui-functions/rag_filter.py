"""
title: AutoWiki RAG
description: Automatically retrieves relevant context from the AutoWiki knowledge base and injects it into the conversation with citations. Suggests saving solved troubleshooting sessions to the wiki.
author: AutoWiki RAG
version: 0.2.0
"""

import json
import re
import httpx
from typing import Optional
from pydantic import BaseModel, Field

# Cheap heuristics for "solved troubleshooting session" detection (no LLM calls)
PROBLEM_RE = re.compile(
    r"(?i)\b(error|failed|failure|exception|traceback|not working|broken|"
    r"502|503|timeout|refused|crash)\b"
)
RESOLVED_RE = re.compile(
    r"(?i)\b(that worked|works now|working now|it works|fixed|solved|resolved|"
    r"risolto|funziona|perfetto|grazie|thanks)\b"
)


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
        suggest_wiki_save: bool = Field(
            default=True,
            description="Suggest saving solved troubleshooting sessions to the wiki"
        )
        suggest_min_messages: int = Field(
            default=8,
            description="Minimum conversation length before suggesting a wiki save"
        )

    def __init__(self):
        self.valves = self.Valves()
        # Chats already nudged (in-process; reset on restart is fine)
        self._suggested: set = set()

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
        """Post-process: suggest saving solved troubleshooting sessions.

        Fires when the conversation is long enough, contains a problem
        marker, and the latest user message signals resolution. One hint
        per chat, appended to the assistant's reply.
        """
        if not self.valves.suggest_wiki_save:
            return body

        messages = body.get("messages", [])
        if len(messages) < self.valves.suggest_min_messages:
            return body

        chat_id = body.get("chat_id")
        if chat_id:
            if chat_id in self._suggested:
                return body
        elif len(messages) > self.valves.suggest_min_messages + 1:
            # No chat_id to dedup on: only fire in the round where the
            # threshold is first crossed, so the hint doesn't repeat.
            return body

        last_assistant = messages[-1] if messages and messages[-1].get("role") == "assistant" else None
        if last_assistant is None or not isinstance(last_assistant.get("content"), str):
            return body

        last_user_text = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = " ".join(
                        p.get("text", "") for p in content if p.get("type") == "text"
                    )
                last_user_text = content
                break

        if not RESOLVED_RE.search(last_user_text):
            return body

        earlier_text = " ".join(
            m.get("content", "") for m in messages[:-2]
            if isinstance(m.get("content"), str)
        )
        if not PROBLEM_RE.search(earlier_text):
            return body

        last_assistant["content"] += (
            "\n\n---\n*This looks like a solved troubleshooting session — "
            'consider saving it with the "Generate Wiki Page" tool.*'
        )
        if chat_id:
            self._suggested.add(chat_id)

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
