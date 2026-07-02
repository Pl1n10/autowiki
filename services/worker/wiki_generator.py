"""AutoWiki Worker — Wiki page generation from chat conversations.

Takes a conversation transcript, sends it to the LLM with a structured
template prompt, and creates a page in Outline — or, when an existing
page covers the same topic, merges the new knowledge into it instead
of creating a duplicate (create-or-update, v0.3).
"""

import logging
from datetime import datetime, timezone
from typing import Optional

from openai import AsyncOpenAI
from sqlalchemy import text as sql_text

from config import get_settings
from database import async_session
from embeddings import EmbeddingService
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

MERGE_TEMPLATE_PROMPT = """You are a technical documentation editor. Below are TWO documents about the same topic: an EXISTING wiki page and NEW content from a recent troubleshooting session.

Produce ONE merged page following these rules:
- Keep the markdown section structure of the existing page (# Title, ## Problem, ## Environment, ...).
- Preserve ALL information from BOTH documents. Never drop details from the existing page.
- Deduplicate repeated commands, steps, and explanations.
- If the new content contradicts the existing page, keep both findings and mark the newer one.
- Keep the existing page's title (the first # heading).
- Add a line `_Updated: {date}_` immediately below the title.
- Return ONLY the merged markdown document, no commentary.

## EXISTING PAGE:

{existing}

## NEW CONTENT:

{new}
"""

# SQL for semantic duplicate detection: best chunk similarity per document,
# restricted to the target collection so we never merge across collections.
_MATCH_SQL = sql_text("""
    SELECT
        document_id,
        document_title,
        MAX(1 - (embedding <=> :embedding::vector)) AS best_score
    FROM document_chunks
    WHERE collection_name = :collection
    GROUP BY document_id, document_title
    ORDER BY best_score DESC
    LIMIT 3
""")


def _normalize_title(title: str) -> str:
    return " ".join(title.casefold().split())


def _strip_h1(markdown: str) -> str:
    """Remove the first top-level heading (used before appending under an existing page)."""
    lines = markdown.split("\n")
    for i, line in enumerate(lines):
        if line.startswith("# "):
            return "\n".join(lines[:i] + lines[i + 1:]).strip()
        if line.strip():
            break
    return markdown.strip()


async def _find_existing_page(
    title: str,
    wiki_content: str,
    collection_name: str,
    collection_id: str,
    outline: OutlineClient,
) -> Optional[dict]:
    """Find an existing page covering the same topic, or None.

    Primary: pgvector similarity of the new content against indexed chunks.
    Secondary: Outline title search — catches just-created drafts that the
    webhook hasn't indexed yet. No fuzzy middle band: an ambiguous match
    creates a duplicate (recoverable) instead of merging into the wrong
    page (destructive).
    """
    # Primary: semantic match against indexed chunks
    try:
        embedder = EmbeddingService()
        embedding = await embedder.embed_query(f"{title}\n\n{wiki_content[:1500]}")
        async with async_session() as session:
            result = await session.execute(
                _MATCH_SQL,
                {"embedding": str(embedding), "collection": collection_name},
            )
            rows = result.fetchall()
        if rows:
            best = rows[0]
            logger.info(
                f"Best semantic match: '{best.document_title}' "
                f"(score={best.best_score:.3f}, threshold={settings.wiki_match_threshold})"
            )
            if float(best.best_score) >= settings.wiki_match_threshold:
                return {
                    "document_id": best.document_id,
                    "title": best.document_title,
                    "match_score": float(best.best_score),
                    "matched_by": "semantic",
                }
    except Exception as e:
        logger.warning(f"Semantic match failed, falling back to title search: {e}")

    # Secondary: exact-ish title match in the same collection
    try:
        norm_new = _normalize_title(title)
        items = await outline.search_documents(title, limit=5)
        for item in items:
            doc = item.get("document", {})
            if doc.get("collectionId") != collection_id:
                continue
            norm_existing = _normalize_title(doc.get("title", ""))
            if not norm_existing:
                continue
            if (
                norm_existing == norm_new
                or norm_existing in norm_new
                or norm_new in norm_existing
            ):
                logger.info(f"Title match: '{doc.get('title')}' ({doc.get('id')})")
                return {
                    "document_id": doc["id"],
                    "title": doc.get("title", title),
                    "match_score": None,
                    "matched_by": "title",
                }
    except Exception as e:
        logger.warning(f"Outline title search failed: {e}")

    return None


async def _llm_merge(client: AsyncOpenAI, existing_text: str, new_content: str) -> str:
    """Merge existing page and new content into one document via LLM."""
    prompt = MERGE_TEMPLATE_PROMPT.format(
        date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        existing=existing_text,
        new=new_content,
    )
    response = await client.chat.completions.create(
        model=settings.summarization_model,
        messages=[
            {"role": "system", "content": "You are a precise technical documentation editor."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
        max_tokens=6000,
    )
    return response.choices[0].message.content or ""


async def _update_existing_page(
    llm_client: AsyncOpenAI,
    outline: OutlineClient,
    match: dict,
    wiki_content: str,
) -> Optional[dict]:
    """Merge new content into an existing page. Returns None if the Outline
    update call fails (caller falls back to creating a new page)."""
    document_id = match["document_id"]
    existing = await outline.get_document(document_id)
    existing_text = existing.get("text", "")

    merged = None
    if len(existing_text) <= settings.wiki_merge_max_chars:
        try:
            candidate = await _llm_merge(llm_client, existing_text, wiki_content)
            # Sanity check: a truncated/refused merge must not wipe the page
            if candidate.strip() and len(candidate) >= 0.5 * len(existing_text):
                merged = candidate
            else:
                logger.warning("LLM merge output failed sanity check, using append mode")
        except Exception as e:
            logger.warning(f"LLM merge failed ({e}), using append mode")
    else:
        logger.info(
            f"Existing page is {len(existing_text)} chars "
            f"(> {settings.wiki_merge_max_chars}), using append mode"
        )

    try:
        if merged is not None:
            # Keep the existing title — no slug/URL churn
            doc = await outline.update_document(document_id, text=merged)
            merge_mode = "llm"
        else:
            date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            addition = f"\n\n---\n\n## Update {date}\n\n{_strip_h1(wiki_content)}"
            doc = await outline.update_document(document_id, text=addition, append=True)
            merge_mode = "append"
    except Exception as e:
        logger.error(f"Outline update failed ({e}), falling back to create")
        return None

    doc = doc or existing
    doc_url = outline.get_document_url(doc)
    logger.info(f"Updated Outline page ({merge_mode}): {doc_url}")

    return {
        "url": doc_url,
        "title": doc.get("title", match["title"]),
        "document_id": document_id,
        "status": "draft" if not doc.get("publishedAt") else "published",
        "action": "updated",
        "match_score": match.get("match_score"),
        "merge_mode": merge_mode,
    }


async def generate_wiki_page(
    conversation: str,
    title_hint: str = "",
    collection_name: str = "AutoWiki",
) -> dict:
    """Generate a wiki page from a conversation and create it in Outline —
    or merge it into an existing page on the same topic.

    Args:
        conversation: The full conversation text to summarize.
        title_hint: Optional title suggestion.
        collection_name: Outline collection to create the page in.

    Returns:
        dict with 'url', 'title', 'document_id', 'action' ("created"/"updated"),
        'match_score' and 'merge_mode' (set when action == "updated").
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

    outline = OutlineClient()
    collection_id = await outline.get_or_create_collection(collection_name)

    # Step 2: Look for an existing page on the same topic (create-or-update)
    if settings.wiki_update_enabled:
        match = await _find_existing_page(
            title, wiki_content, collection_name, collection_id, outline
        )
        if match:
            result = await _update_existing_page(client, outline, match, wiki_content)
            if result:
                result["collection_id"] = collection_id
                return result

    # Step 3: Create a new page in Outline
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
        "action": "created",
        "match_score": None,
        "merge_mode": None,
    }
