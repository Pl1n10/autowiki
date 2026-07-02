"""AutoWiki Worker — Configuration via environment variables."""

from pydantic_settings import BaseSettings
from pydantic import field_validator
from functools import lru_cache

# Locked: nomic-embed-text produces 768-dim vectors.
# Changing this requires a full reindex AND SQL schema migration.
REQUIRED_EMBEDDING_DIMENSIONS = 768


class Settings(BaseSettings):
    # Database
    database_url: str  # async (asyncpg)
    database_url_sync: str  # sync (psycopg2) for migrations

    # Outline
    outline_api_url: str = "http://outline:3000/api"
    outline_api_token: str = ""
    outline_public_url: str = "https://wiki.autowiki.lan"

    # LLM (OpenRouter / OpenAI-compatible)
    openai_api_base_url: str = "https://openrouter.ai/api/v1"
    openai_api_key: str = ""
    summarization_model: str = "anthropic/claude-sonnet-4-20250514"

    # Embeddings (Ollama — may be remote via Tailscale)
    ollama_base_url: str = "http://ollama:11434"
    embedding_model: str = "nomic-embed-text"
    embedding_dimensions: int = REQUIRED_EMBEDDING_DIMENSIONS

    # Security
    worker_secret: str = ""
    webhook_secret: str = ""  # Separate secret for Outline webhooks

    # Chunking
    chunk_size: int = 500  # tokens
    chunk_overlap: int = 50  # tokens

    # Retrieval
    retrieval_top_k: int = 5
    retrieval_score_threshold: float = 0.3

    # Scheduled reindex — safety net for missed Outline webhooks (0 = disabled)
    reindex_interval_hours: float = 0.0

    # Create-or-update wiki generation
    wiki_update_enabled: bool = True        # False = always create (v0.2 behavior)
    wiki_match_threshold: float = 0.80      # min cosine similarity for a confident match
    wiki_merge_max_chars: int = 60_000      # bigger existing pages get append, not LLM merge

    @field_validator("embedding_dimensions")
    @classmethod
    def validate_embedding_dimensions(cls, v: int) -> int:
        if v != REQUIRED_EMBEDDING_DIMENSIONS:
            raise ValueError(
                f"EMBEDDING_DIMENSIONS must be {REQUIRED_EMBEDDING_DIMENSIONS} "
                f"(got {v}). The DB schema and HNSW index are locked to this value. "
                f"Changing dimensions requires a full reindex and schema migration."
            )
        return v

    class Config:
        env_file = ".env"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
