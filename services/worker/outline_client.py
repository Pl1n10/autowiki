"""AutoWiki Worker — Outline Wiki API client."""

import httpx
from typing import Optional
from config import get_settings

settings = get_settings()


class OutlineClient:
    """Async client for Outline Wiki API."""

    def __init__(self):
        self.base_url = settings.outline_api_url
        self.token = settings.outline_api_token
        self.public_url = settings.outline_public_url
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        # Per-instance cache: a full reindex shares one client and would
        # otherwise hit /collections.list once per document.
        self._collections_cache: Optional[list] = None

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request(
                method,
                f"{self.base_url}{path}",
                headers=self.headers,
                **kwargs,
            )
            resp.raise_for_status()
            return resp.json()

    async def get_document(self, document_id: str) -> dict:
        """Fetch a document by ID."""
        data = await self._request("POST", "/documents.info", json={"id": document_id})
        return data.get("data", {})

    async def create_document(
        self,
        title: str,
        text: str,
        collection_id: str,
        publish: bool = False,
    ) -> dict:
        """Create a new document in Outline."""
        data = await self._request(
            "POST",
            "/documents.create",
            json={
                "title": title,
                "text": text,
                "collectionId": collection_id,
                "publish": publish,
            },
        )
        return data.get("data", {})

    async def update_document(
        self,
        document_id: str,
        text: str,
        title: Optional[str] = None,
        append: bool = False,
    ) -> dict:
        """Update an existing document.

        With append=True, `text` is appended to the document instead of
        replacing it. Omitting `title` keeps the current title (and slug).
        """
        payload = {"id": document_id, "text": text, "append": append}
        if title:
            payload["title"] = title
        data = await self._request("POST", "/documents.update", json=payload)
        return data.get("data", {})

    async def list_collections(self) -> list:
        """List all collections (cached per client instance)."""
        if self._collections_cache is None:
            data = await self._request("POST", "/collections.list", json={})
            self._collections_cache = data.get("data", [])
        return self._collections_cache

    async def get_or_create_collection(self, name: str = "AutoWiki") -> str:
        """Get collection ID by name, or create it."""
        collections = await self.list_collections()
        for c in collections:
            if c["name"] == name:
                return c["id"]
        # Create it (and invalidate the cache, which is now stale)
        data = await self._request(
            "POST",
            "/collections.create",
            json={"name": name, "description": "Auto-generated troubleshooting docs"},
        )
        self._collections_cache = None
        return data["data"]["id"]

    async def search_documents(self, query: str, limit: int = 10) -> list:
        """Search documents in Outline.

        Returns raw search items shaped {"ranking": ..., "context": ...,
        "document": {...}} — NOT plain documents. Callers must unwrap
        item["document"]. Results include the API token user's own drafts.
        """
        data = await self._request(
            "POST",
            "/documents.search",
            json={"query": query, "limit": limit},
        )
        return data.get("data", [])

    async def list_documents(
        self, collection_id: Optional[str] = None, offset: int = 0, limit: int = 100
    ) -> list:
        """List documents, optionally filtered by collection."""
        payload = {"offset": offset, "limit": limit}
        if collection_id:
            payload["collectionId"] = collection_id
        data = await self._request("POST", "/documents.list", json=payload)
        return data.get("data", [])

    def get_document_url(self, doc: dict) -> str:
        """Build public URL for a document."""
        slug = doc.get("url", doc.get("urlId", ""))
        if slug.startswith("/"):
            return f"{self.public_url}{slug}"
        return f"{self.public_url}/doc/{slug}"
