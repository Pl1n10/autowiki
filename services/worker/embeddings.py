"""AutoWiki Worker — Embedding generation via Ollama.

Ollama may be local (Docker) or remote (another node via Tailscale).
All calls include timeout handling and retry logic for network resilience.
"""

import asyncio
import httpx
import logging

from config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

# Retry config for Ollama calls (especially relevant for remote/Tailscale)
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2.0  # seconds, exponential: 2, 4, 8

# Timeouts tuned for remote Ollama over Tailscale
CONNECT_TIMEOUT = 10.0   # connection establishment
EMBED_TIMEOUT = 120.0     # per embedding request
PULL_TIMEOUT = 600.0      # model pull (large download)
TAGS_TIMEOUT = 15.0       # listing models


class EmbeddingService:
    """Generate embeddings using Ollama (local or remote via Tailscale).

    OLLAMA_BASE_URL can be:
      - http://ollama:11434        (local Docker container)
      - http://100.x.x.x:11434    (remote node via Tailscale)
    """

    def __init__(self):
        self.ollama_url = settings.ollama_base_url.rstrip("/")
        self.model = settings.embedding_model
        self._model_pulled = False

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        timeout: float = EMBED_TIMEOUT,
        **kwargs,
    ) -> httpx.Response:
        """HTTP request with exponential backoff retry.

        Retries on connection errors and 5xx responses.
        Does NOT retry on 4xx (client errors).
        """
        last_exc = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(timeout, connect=CONNECT_TIMEOUT)
                ) as client:
                    resp = await client.request(method, url, **kwargs)
                    if resp.status_code >= 500 and attempt < MAX_RETRIES:
                        logger.warning(
                            f"Ollama returned {resp.status_code}, "
                            f"retry {attempt}/{MAX_RETRIES}"
                        )
                        await asyncio.sleep(RETRY_BACKOFF_BASE ** attempt)
                        continue
                    resp.raise_for_status()
                    return resp
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as e:
                last_exc = e
                if attempt < MAX_RETRIES:
                    wait = RETRY_BACKOFF_BASE ** attempt
                    logger.warning(
                        f"Ollama connection failed ({type(e).__name__}), "
                        f"retry {attempt}/{MAX_RETRIES} in {wait}s — {self.ollama_url}"
                    )
                    await asyncio.sleep(wait)
                else:
                    logger.error(
                        f"Ollama unreachable after {MAX_RETRIES} attempts: "
                        f"{self.ollama_url} — {e}"
                    )
        raise last_exc  # type: ignore[misc]

    async def ensure_model(self):
        """Pull the embedding model if not already available."""
        if self._model_pulled:
            return
        try:
            resp = await self._request_with_retry(
                "GET", f"{self.ollama_url}/api/tags", timeout=TAGS_TIMEOUT
            )
            models = resp.json().get("models", [])
            model_names = [m["name"] for m in models]

            if self.model not in model_names and f"{self.model}:latest" not in model_names:
                logger.info(f"Pulling embedding model: {self.model}")
                resp = await self._request_with_retry(
                    "POST",
                    f"{self.ollama_url}/api/pull",
                    json={"name": self.model},
                    timeout=PULL_TIMEOUT,
                )
                logger.info(f"Model {self.model} pulled successfully")

            self._model_pulled = True
        except Exception as e:
            logger.error(f"Failed to ensure embedding model at {self.ollama_url}: {e}")
            raise

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Generate embeddings for a list of texts.

        Tries batch API first (Ollama 0.4+), falls back to sequential.
        """
        await self.ensure_model()

        try:
            return await self._batch_embed(texts)
        except Exception as e:
            logger.warning(f"Batch embed failed, falling back to sequential: {e}")
            return await self._sequential_embed(texts)

    async def _batch_embed(self, texts: list[str]) -> list[list[float]]:
        """Batch embedding via Ollama /api/embed."""
        resp = await self._request_with_retry(
            "POST",
            f"{self.ollama_url}/api/embed",
            json={"model": self.model, "input": texts},
        )
        data = resp.json()
        return data["embeddings"]

    async def _sequential_embed(self, texts: list[str]) -> list[list[float]]:
        """Sequential embedding fallback."""
        embeddings = []
        for text in texts:
            resp = await self._request_with_retry(
                "POST",
                f"{self.ollama_url}/api/embeddings",
                json={"model": self.model, "prompt": text},
                timeout=60.0,
            )
            data = resp.json()
            embeddings.append(data["embedding"])
        return embeddings

    async def embed_query(self, query: str) -> list[float]:
        """Embed a single query string."""
        results = await self.embed_texts([query])
        return results[0]
