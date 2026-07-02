"""
title: Generate Wiki Page
description: Convert the current conversation into a structured troubleshooting wiki page in Outline. Updates the existing page if one already covers the topic.
author: AutoWiki RAG
version: 0.2.0
"""

import json
import httpx
from typing import Optional
from pydantic import BaseModel, Field


class Tools:
    """Open WebUI Tool: Generate Wiki Page from conversation."""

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
        collection_name: str = Field(
            default="AutoWiki",
            description="Outline collection name for generated pages"
        )

    def __init__(self):
        self.valves = self.Valves()

    async def generate_wiki_page(
        self,
        title_hint: str = "",
        __messages__: list[dict] = [],
        __user__: dict = {},
    ) -> str:
        """Generate a structured wiki page from this conversation.

        Call this when you want to save the current troubleshooting session
        as a wiki page. The conversation will be summarized into a structured
        document with Problem, Root Cause, Solution, Commands Used, etc.

        :param title_hint: Optional title for the wiki page. Leave empty for auto-detection.
        :return: A message with the URL to the created wiki page.
        """
        # Build conversation transcript from messages
        conversation_parts = []
        for msg in __messages__:
            role = msg.get("role", "unknown").upper()
            content = msg.get("content", "")
            if isinstance(content, list):
                # Handle multi-part content (text + images)
                text_parts = [p.get("text", "") for p in content if p.get("type") == "text"]
                content = "\n".join(text_parts)
            conversation_parts.append(f"**{role}**: {content}")

        conversation_text = "\n\n---\n\n".join(conversation_parts)

        if not conversation_text.strip():
            return "❌ No conversation content found to generate a wiki page from."

        # Call worker API
        headers = {"Content-Type": "application/json"}
        if self.valves.worker_secret:
            headers["Authorization"] = f"Bearer {self.valves.worker_secret}"

        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await client.post(
                    f"{self.valves.worker_api_url}/api/generate-wiki",
                    headers=headers,
                    json={
                        "conversation": conversation_text,
                        "title_hint": title_hint,
                        "collection_name": self.valves.collection_name,
                    },
                )
                response.raise_for_status()
                result = response.json()

            url = result.get("url", "")
            title = result.get("title", "Untitled")
            status = result.get("status", "unknown")
            action = result.get("action", "created")

            if action == "updated":
                match_score = result.get("match_score")
                similarity = f", similarity {match_score:.2f}" if match_score else ""
                return (
                    f"✅ **Wiki page updated!**\n\n"
                    f"**Title:** {title}\n"
                    f"**Status:** {status}\n"
                    f"**URL:** [{title}]({url})\n\n"
                    f"An existing page on this topic was found in the "
                    f"**{self.valves.collection_name}** collection{similarity}, so the new "
                    f"knowledge was merged into it instead of creating a duplicate."
                )

            return (
                f"✅ **Wiki page created!**\n\n"
                f"**Title:** {title}\n"
                f"**Status:** {status}\n"
                f"**URL:** [{title}]({url})\n\n"
                f"The page has been created as a draft in the **{self.valves.collection_name}** "
                f"collection. Review and publish it when ready."
            )

        except httpx.HTTPStatusError as e:
            return f"❌ Failed to generate wiki page: HTTP {e.response.status_code} — {e.response.text}"
        except Exception as e:
            return f"❌ Failed to generate wiki page: {str(e)}"
