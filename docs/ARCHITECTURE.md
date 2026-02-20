# AutoWiki RAG — Architecture (v2)

## Overview

AutoWiki RAG is a self-hosted system that captures troubleshooting knowledge from AI
conversations and converts it into structured wiki documentation with RAG-powered retrieval.

## Networking Model

```
┌──────────────────────────────────────────────────────────────────────┐
│                        Internet / Users                               │
└───────────────────────────┬──────────────────────────────────────────┘
                            │
                    ┌───────▼────────┐
                    │  Cloudflare    │   TLS termination, DDoS protection,
                    │  Tunnel        │   routes to caddy:80 on the VM
                    └───────┬────────┘
                            │
┌───────────────────────────▼──────────────────────────────────────────┐
│                     Proxmox VM (Ubuntu 24.04)                         │
│                     Tailscale installed on HOST                        │
│                                                                       │
│  ┌─────────────────── Docker Network (autowiki) ──────────────────┐  │
│  │                                                                 │  │
│  │  ┌──────────┐                                                   │  │
│  │  │  Caddy   │ :80  ← Cloudflare Tunnel connects here           │  │
│  │  │  (proxy) │       ← Tailscale direct access also works       │  │
│  │  └────┬─────┘                                                   │  │
│  │       │  routes by Host header                                  │  │
│  │       ├──→ openwebui:8080    (chat.*)                           │  │
│  │       ├──→ outline:3000      (wiki.*)                           │  │
│  │       ├──→ authentik:9000    (auth.*)                           │  │
│  │       └──→ worker:8000       (api.*)                            │  │
│  │                                                                 │  │
│  │  ┌───────────┐  ┌────────┐  ┌───────────┐                      │  │
│  │  │ PostgreSQL│  │ Redis  │  │ Authentik  │                      │  │
│  │  │ +pgvector │  │        │  │ (OIDC)     │                      │  │
│  │  └───────────┘  └────────┘  └────────────┘                      │  │
│  └─────────────────────────────────────────────────────────────────┘  │
│                                                                       │
│  Tailscale (host) ──────────→  Remote Ollama node (100.x.x.x:11434) │
│                                                                       │
└───────────────────────────────────────────────────────────────────────┘
```

## Key Points

**Cloudflare Tunnel** terminates TLS externally. Caddy only does HTTP routing internally.
No ports need to be exposed to the public internet. Cloudflare Tunnel agent
(`cloudflared`) runs on the host and connects to `caddy:80`.

**Tailscale** runs on the host (NOT in Docker). Docker containers reach Tailscale IPs
via `extra_hosts: host.docker.internal:host-gateway` which routes through the host's
network stack where Tailscale is available.

**Ollama** runs on a separate Proxmox node with GPU, reachable via Tailscale at
`http://100.x.x.x:11434`. The worker connects to it with retry logic for resilience.

**Webhooks** from Outline to the worker use Docker-internal networking
(`http://autowiki-worker:8000/api/webhook/outline`). Protected by a Bearer token
(`WEBHOOK_SECRET`). To expose externally later, route through Cloudflare Tunnel.

## Key Decisions

### pgvector over Qdrant
- PostgreSQL is already required by Outline, Authentik, and Open WebUI
- Adding pgvector (separate `autowiki` database) avoids a new container
- 16 GB RAM constraint → fewer services = better
- Embedding dimension locked to 768 (nomic-embed-text)

### Remote Ollama via Tailscale
- Ollama runs on a GPU node for faster inference
- Worker has retry logic with exponential backoff for Tailscale connectivity
- Optional: can run local Ollama via `docker compose --profile local-ollama up -d`

### Custom RAG Middleware
- Full control over chunking (markdown-aware splitting)
- Citation injection with Outline page URLs + heading anchors
- Version-aware reindexing with content hash deduplication
- Unique constraint `(document_id, doc_version, chunk_index)` prevents duplicates

## Data Flow

### Generate Wiki Page (Phase 1)
```
User in Open WebUI → "Generate Wiki Page" tool
  → Worker API /api/generate-wiki
    → Sends conversation to LLM (OpenRouter) with template prompt
    → Creates page in Outline via API
    → Returns Outline URL to user
```

### Index on Edit (Phase 2)
```
Outline page saved → Webhook POST to Worker (Docker internal)
  → Worker fetches full document via Outline API
  → Chunks text (markdown-aware, ~500 tokens per chunk)
  → Computes content hash per chunk
  → Generates embeddings via Ollama (remote Tailscale)
  → Upserts into pgvector (dedup by content hash)
  → Deletes stale chunks from previous version
```

### RAG Retrieval (Phase 3)
```
User asks question in Open WebUI
  → Open WebUI RAG Filter function intercepts
  → Calls Worker API /api/retrieve
  → Worker embeds query via Ollama → pgvector similarity search
  → Returns ranked chunks with metadata + citations
  → Function injects context into prompt
  → LLM answers with [Source N] references
```
