"""AutoWiki Worker — Markdown-aware text chunking.

Strategy:
  1. Split by markdown headings first (natural section boundaries)
  2. Within each section, split by token count with overlap
  3. Track the nearest heading for each chunk (used for citation anchors)
  4. Compute content hashes for deduplication / update detection
"""

import hashlib
import re
from dataclasses import dataclass

import tiktoken

from config import get_settings

settings = get_settings()

# Use cl100k_base tokenizer (same as GPT-4 / Claude-compatible)
_encoder = tiktoken.get_encoding("cl100k_base")


@dataclass
class Chunk:
    text: str
    heading: str  # nearest heading
    chunk_index: int
    content_hash: str
    token_count: int


def count_tokens(text: str) -> int:
    return len(_encoder.encode(text))


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


def split_by_headings(markdown: str) -> list[tuple[str, str]]:
    """Split markdown into (heading, body) sections.

    Returns a list of tuples where the heading is the nearest # heading
    and body is the text until the next heading.
    """
    # Match markdown headings (# through ####)
    heading_pattern = re.compile(r"^(#{1,4})\s+(.+)$", re.MULTILINE)

    sections = []
    last_pos = 0
    last_heading = ""

    for match in heading_pattern.finditer(markdown):
        # Capture text before this heading
        if last_pos < match.start():
            body = markdown[last_pos : match.start()].strip()
            if body:
                sections.append((last_heading, body))

        last_heading = match.group(2).strip()
        last_pos = match.end()

    # Capture remaining text after last heading
    remaining = markdown[last_pos:].strip()
    if remaining:
        sections.append((last_heading, remaining))

    # If no headings found, return entire text as one section
    if not sections:
        sections = [("", markdown.strip())]

    return sections


def chunk_section(text: str, heading: str, start_index: int) -> list[Chunk]:
    """Split a section into chunks of ~chunk_size tokens with overlap."""
    tokens = _encoder.encode(text)
    chunk_size = settings.chunk_size
    overlap = settings.chunk_overlap

    if len(tokens) <= chunk_size:
        return [
            Chunk(
                text=text.strip(),
                heading=heading,
                chunk_index=start_index,
                content_hash=compute_hash(text),
                token_count=len(tokens),
            )
        ]

    chunks = []
    pos = 0
    idx = start_index

    while pos < len(tokens):
        end = min(pos + chunk_size, len(tokens))
        chunk_tokens = tokens[pos:end]
        chunk_text = _encoder.decode(chunk_tokens).strip()

        if chunk_text:
            chunks.append(
                Chunk(
                    text=chunk_text,
                    heading=heading,
                    chunk_index=idx,
                    content_hash=compute_hash(chunk_text),
                    token_count=len(chunk_tokens),
                )
            )
            idx += 1

        # Advance with overlap
        pos = end - overlap if end < len(tokens) else end

    return chunks


def chunk_document(title: str, markdown: str) -> list[Chunk]:
    """Chunk an entire markdown document.

    Returns a list of Chunk objects with heading context and content hashes.
    """
    # Prepend title as context for the first chunk
    if title and not markdown.startswith(f"# {title}"):
        markdown = f"# {title}\n\n{markdown}"

    sections = split_by_headings(markdown)
    all_chunks = []
    chunk_idx = 0

    for heading, body in sections:
        section_chunks = chunk_section(body, heading, chunk_idx)
        all_chunks.extend(section_chunks)
        chunk_idx += len(section_chunks)

    return all_chunks
