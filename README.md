# AutoWiki RAG

A self-hosted system that turns AI troubleshooting conversations into structured wiki documentation, then makes that knowledge searchable through RAG-powered retrieval with citations.

**The problem:** You solve a complex infrastructure issue with help from an AI chat. The conversation is useful, but it's buried in chat history. Next time the same issue hits, you start from scratch.

**The solution:** One click in your chat turns the conversation into a structured wiki page (Problem → Root Cause → Solution → Commands Used). That page gets automatically indexed for vector search. Next time you ask a related question, the system retrieves and cites your own documentation.

## How It Works

```
┌─────────────┐     ┌──────────────┐     ┌──────────────┐
│  Open WebUI │────→│  AutoWiki    │────→│  Outline     │
│  (chat)     │     │  Worker      │     │  Wiki        │
│             │←────│  (FastAPI)   │←────│              │
└─────────────┘     └──────┬───────┘     └──────────────┘
                           │
                    ┌──────▼───────┐
                    │  PostgreSQL  │
                    │  + pgvector  │
                    └──────────────┘
```

**Phase 1 — Generate:** Chat with an LLM in Open WebUI. When you solve something, call the "Generate Wiki Page" tool. The worker summarizes the conversation using a structured template and creates a draft page in Outline.

**Phase 2 — Index:** When any Outline page is created or edited, a webhook triggers the worker to chunk the document (markdown-aware), generate embeddings via Ollama, and store them in pgvector. Content hashing ensures only changed chunks get re-embedded.

**Phase 3 — Retrieve:** When you ask a question in Open WebUI, a filter function queries the worker for relevant chunks, which are injected into the prompt with citations linking back to the exact Outline page and section.

## Stack

| Component | Service | Role |
|-----------|---------|------|
| Chat UI | [Open WebUI](https://github.com/open-webui/open-webui) | AI chat interface, connected to OpenRouter |
| Wiki | [Outline](https://github.com/outline/outline) | Structured documentation and knowledge base |
| Auth | [Authentik](https://goauthentik.io/) | SSO / OIDC provider |
| Worker | FastAPI (Python) | Wiki generation, chunking, indexing, retrieval |
| Embeddings | [Ollama](https://ollama.ai/) (`nomic-embed-text`) | 768-dim local embeddings, zero API cost |
| Vector DB | PostgreSQL + [pgvector](https://github.com/pgvector/pgvector) | Embedding storage and similarity search |
| Cache | Redis | Session store for Outline and Authentik |
| Proxy | [Caddy](https://caddyserver.com/) | Internal HTTP reverse proxy |

## Infrastructure

Designed for a **single Proxmox VM** (4 vCPU, 16 GB RAM, 256 GB SSD) running Ubuntu Server 24.04.

**Networking model:**
- **Cloudflare Tunnel** handles external access and TLS termination
- **Tailscale** runs on the VM host for private network connectivity
- **Caddy** routes HTTP internally (no TLS — Cloudflare does it)
- **Ollama** runs on a separate node with GPU, reached via Tailscale
- All Docker services communicate over an internal bridge network

No ports are exposed to the public internet. No Tailscale containers.

## Quick Start

```bash
# Clone and configure
git clone https://github.com/youruser/autowiki-rag.git
cd autowiki-rag
cp .env.example .env

# Generate all secrets at once
sed -i "s/CHANGE_ME_pg_super_secret_2024/$(openssl rand -hex 24)/" .env
sed -i "0,/CHANGE_ME_run_openssl_rand_hex_32/s//$(openssl rand -hex 32)/" .env
sed -i "0,/CHANGE_ME_run_openssl_rand_hex_32/s//$(openssl rand -hex 32)/" .env
sed -i "s/CHANGE_ME_run_openssl_rand_hex_64/$(openssl rand -hex 64)/" .env
sed -i "s/CHANGE_ME_shared_secret_for_worker_api/$(openssl rand -hex 32)/" .env
sed -i "s/CHANGE_ME_webhook_secret/$(openssl rand -hex 32)/" .env
sed -i "s/CHANGE_ME_initial_admin_password/$(openssl rand -hex 16)/" .env

# Set your OpenRouter API key and Ollama Tailscale IP
nano .env

# Launch
docker compose up -d
```

See **[docs/SETUP.md](docs/SETUP.md)** for the complete walkthrough including Authentik OIDC configuration, Outline API token setup, Open WebUI function installation, and Cloudflare Tunnel setup.

## Project Structure

```
autowiki-rag/
├── docker-compose.yml              # Full stack (all phases)
├── .env.example                    # Environment template with all secrets
├── CLAUDE.md                       # AI assistant context for this project
│
├── services/
│   ├── worker/                     # AutoWiki Worker (FastAPI)
│   │   ├── Dockerfile
│   │   ├── main.py                 #   API: generate-wiki, webhook, retrieve, reindex
│   │   ├── config.py               #   Settings + dimension validation
│   │   ├── database.py             #   SQLAlchemy models + pgvector
│   │   ├── outline_client.py       #   Outline Wiki API client
│   │   ├── wiki_generator.py       #   Conversation → structured wiki page
│   │   ├── chunking.py             #   Markdown-aware text chunking
│   │   ├── embeddings.py           #   Ollama embedding with retry logic
│   │   ├── retrieval.py            #   Vector search + citation formatting
│   │   └── requirements.txt
│   └── caddy/
│       └── Caddyfile               #   HTTP reverse proxy (host-based routing)
│
├── openwebui-functions/
│   ├── generate_wiki_tool.py       # Open WebUI Tool: "Generate Wiki Page"
│   └── rag_filter.py              # Open WebUI Filter: RAG context injection
│
├── scripts/
│   ├── init-databases.sql          # PostgreSQL init (pgvector + pgcrypto + schema)
│   ├── migrate-v2.sql             # Migration for existing v0.1 databases
│   └── backup.sh                   # Scheduled pg_dump + file backup
│
└── docs/
    ├── ARCHITECTURE.md             # System design, diagrams, data flows
    ├── SETUP.md                    # Step-by-step deployment guide
    └── SECURITY.md                 # Security model and hardening checklist
```

## Key Design Decisions

**pgvector instead of Qdrant** — PostgreSQL is already required by three services. Adding pgvector to a separate database avoids another container and ~1 GB RAM. HNSW index handles sub-100K vectors comfortably.

**Embedding dimensions locked to 768** — The DB schema, HNSW index, and worker config all enforce 768 dimensions (nomic-embed-text). Changing requires a full reindex and schema migration. The worker fails fast on startup if there's a mismatch.

**Markdown-aware chunking** — Documents are split by heading boundaries first, then by token count (~500 tokens, 50 overlap). Each chunk carries its nearest heading for citation anchors. Content hashes enable incremental reindexing.

**Separate webhook secret** — `WEBHOOK_SECRET` is distinct from `WORKER_SECRET`. The webhook is Docker-internal for MVP but the token provides defense-in-depth and makes external exposure straightforward later.

## Phased Deployment

All services run from a single compose file. Features activate progressively:

| Phase | What You Get | Activation |
|-------|-------------|------------|
| **1** | Chat with LLM + Wiki + "Generate Wiki Page" from conversations | `docker compose up -d` + install Open WebUI tool |
| **2** | Automatic indexing when wiki pages are created or edited | Configure Outline webhook → worker |
| **3** | RAG retrieval with citations injected into chat context | Enable RAG filter function in Open WebUI |

## API Endpoints

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| `GET` | `/api/health` | None | Health check |
| `GET` | `/api/stats` | None | Indexing statistics |
| `POST` | `/api/generate-wiki` | `WORKER_SECRET` | Generate wiki page from conversation (updates existing page on topic match) |
| `POST` | `/api/webhook/outline` | `WEBHOOK_SECRET` | Receive Outline edit webhooks |
| `POST` | `/api/retrieve` | `WORKER_SECRET` | RAG query with citations |
| `POST` | `/api/reindex` | `WORKER_SECRET` | Full reindex of all documents |

## Backup

**Primary:** Proxmox VM snapshots (recommended before upgrades).

**Application-level:** `scripts/backup.sh` runs pg_dump for all databases + copies Outline file storage. Schedule via cron:

```bash
echo "0 3 * * * /opt/autowiki-rag/scripts/backup.sh >> /var/log/autowiki-backup.log 2>&1" | crontab -
```

Embeddings can always be rebuilt from source documents via `/api/reindex`.

## Roadmap

- [ ] Open WebUI OIDC integration with Authentik (unified SSO)
- [x] Periodic scheduled reindex as safety net (v0.3, `REINDEX_INTERVAL_HOURS`)
- [ ] Chat transcript indexing (Open WebUI conversations → searchable)
- [ ] Multi-collection RAG scoping (per-project knowledge bases)
- [x] Semantic duplicate detection across wiki pages (v0.3, create-or-update on generation; no dedup of pre-existing duplicates yet)
- [ ] MCP server for Claude Code / Claude Desktop integration
- [ ] Prometheus metrics + Grafana dashboard
- [ ] GitOps: wiki pages synced to a git repository

## Contributing

This is a personal infrastructure project. Issues and ideas welcome. PRs should keep things simple — this runs on a single VM and should stay easy to operate.

## License

MIT
