"""AutoWiki Worker — Wiki page generation from chat conversations.

Takes a conversation transcript, sends it to the LLM with a structured
template prompt, and creates a page in Outline.
"""

import logging
from openai import AsyncOpenAI

from config import get_settings
from outline_client import OutlineClient

settings = get_settings()
logger = logging.getLogger(__name__)

WIKI_TEMPLATE_PROMPT = """You are a technical documentation writer. Your task is to convert a troubleshooting conversation into a structured wiki page.

Analyze the following conversation and produce a well-organized technical document using this EXACT markdown template. Fill in every section that has relevant information. If a section is not applicable, write "N/A" but keep the heading.

## Template:

# {title}

## Problem
_Clear description of the issue, including error messages if any._

## Environment
_Systems, versions, configurations involved._

| Component | Detail |
|-----------|--------|
| OS | |
| Service | |
| Version | |

## Root Cause
_What was ultimately identified as the cause._

## Steps Taken
_Chronological troubleshooting steps, including dead ends._

1. ...
2. ...

## Commands Used
_All significant commands run during troubleshooting._

```bash
# command 1
# command 2
```

## Solution
_The fix that resolved the issue._

## Verification
_How the fix was confirmed to work._

## Lessons Learned
_Key takeaways, things to check first next time._

## Related
_Links, references, related topics._

---

## Rules:
- Write in third person ("The issue was...", "The team found...")
- Be concise but thorough
- Include actual commands, paths, and config snippets from the conversation
- Generate a descriptive title if one isn't obvious
- Use proper markdown formatting
- DO NOT invent information not present in the conversation

## Conversation to convert:

{conversation}
"""


async def generate_wiki_page(
    conversation: str,
    title_hint: str = "",
    collection_name: str = "AutoWiki",
) -> dict:
    """Generate a wiki page from a conversation and create it in Outline.

    Args:
        conversation: The full conversation text to summarize.
        title_hint: Optional title suggestion.
        collection_name: Outline collection to create the page in.

    Returns:
        dict with 'url', 'title', 'document_id'
    """
    client = AsyncOpenAI(
        base_url=settings.openai_api_base_url,
        api_key=settings.openai_api_key,
    )

    # Step 1: Generate structured document via LLM
    logger.info("Generating wiki page via LLM...")
    prompt = WIKI_TEMPLATE_PROMPT.format(
        title=title_hint or "Auto-detected from conversation",
        conversation=conversation,
    )

    response = await client.chat.completions.create(
        model=settings.summarization_model,
        messages=[
            {"role": "system", "content": "You are a precise technical documentation writer."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.3,
        max_tokens=4000,
    )

    wiki_content = response.choices[0].message.content
    logger.info(f"LLM generated {len(wiki_content)} chars of wiki content")

    # Extract title from the generated content (first # heading)
    title = title_hint
    for line in wiki_content.split("\n"):
        if line.startswith("# ") and not title:
            title = line[2:].strip()
            break
    if not title:
        title = "Untitled Troubleshooting Page"

    # Step 2: Create page in Outline
    outline = OutlineClient()
    collection_id = await outline.get_or_create_collection(collection_name)

    doc = await outline.create_document(
        title=title,
        text=wiki_content,
        collection_id=collection_id,
        publish=False,  # Create as draft first
    )

    doc_url = outline.get_document_url(doc)
    logger.info(f"Created Outline page: {doc_url}")

    return {
        "url": doc_url,
        "title": title,
        "document_id": doc["id"],
        "collection_id": collection_id,
        "status": "draft",
    }
