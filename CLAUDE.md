# CLAUDE.md — AutoWiki RAG

> Project context for AI assistants (Claude Code, Claude Desktop, Cursor, etc.)
> Last updated: 2026-07

## What This Project Is

AutoWiki RAG is a self-hosted system that captures troubleshooting knowledge from AI conversations and converts it into structured wiki documentation with RAG-powered retrieval. It's a personal "second brain" for a DevOps engineer / sysadmin.

The core loop: chat with LLM → generate structured wiki page → auto-index for search → retrieve with citations in future conversations.

## Owner Context

Single technical user (DevOps/sysadmin). Runs on a homelab Proxmox cluster. Comfortable with Docker, Python, PostgreSQL, and infrastructure automation. Prefers practical, production-sane solutions over theoretical purity. Works in both English and Italian.

## Tech Stack

- **Runtime:** Docker Compose on Ubuntu 24.04 (Proxmox VM, 4 vCPU / 16 GB RAM / 256 GB SSD)
- **Worker:** Python 3.12 / FastAPI / SQLAlchemy (async) / httpx
- **Database:** PostgreSQL 16 with pgvector (HNSW index, 768 dimensions)
- **Wiki:** Outline (connected via REST API, OIDC auth via Authentik)
- **Chat:** Open WebUI (OpenRouter for LLM, custom Tool + Filter functions)
- **Embeddings:** Ollama running `nomic-embed-text` on a remote GPU node via Tailscale
- **Auth:** Authentik (OIDC provider)
- **Proxy:** Caddy (HTTP only, internal — Cloudflare Tunnel handles TLS)
- **Cache:** Redis (sessions for Outline + Authentik)

## Networking Model

This is important — the networking is non-standard:

- **Cloudflare Tunnel** terminates TLS externally and routes to Caddy :80 on the VM
- **Tailscale** runs on the VM host (NOT in Docker) for private network connectivity
- **Ollama** is on a separate Proxmox node, reachable via Tailscale IP (e.g., `http://100.x.x.x:11434`)
- Docker containers reach Tailscale IPs through `extra_hosts: host.docker.internal:host-gateway`
- No ports exposed to public internet. Caddy binds to 0.0.0.0:80 (reached by Cloudflare Tunnel and Tailscale)
- Webhooks from Outline to Worker are Docker-internal (`http://autowiki-worker:8000`)

## Project Structure

```
services/worker/          # FastAPI backend — the core of the system
  main.py                 # All API endpoints (generate-wiki, webhook, retrieve, reindex)
  config.py               # Pydantic settings, dimension validation
  database.py             # SQLAlchemy models for document_chunks + indexing_log
  outline_client.py       # Async Outline Wiki API client
  wiki_generator.py       # LLM-powered conversation → wiki page conversion
  chunking.py             # Markdown-aware text chunking with heading tracking
  embeddings.py           # Ollama client with retry logic for remote access
  retrieval.py            # pgvector similarity search + citation formatting

services/caddy/Caddyfile  # Host-based HTTP routing

openwebui-functions/      # Installed manually in Open WebUI admin
  generate_wiki_tool.py   # Tool: "Generate Wiki Page" from conversation
  rag_filter.py           # Filter: injects RAG context into every message

scripts/
  init-databases.sql      # Creates all DBs + pgvector/pgcrypto extensions + schema
  migrate-v2.sql          # Idempotent migration for existing v0.1 databases
  backup.sh               # pg_dump all DBs + Outline files → /data/backups/
```

## Database Schema (autowiki DB)

Two tables in the `autowiki` PostgreSQL database:

### document_chunks
Stores chunked and embedded wiki content for RAG retrieval.

| Column | Type | Notes |
|--------|------|-------|
| id | UUID | PK, gen_random_uuid() |
| document_id | TEXT | Outline document ID |
| document_title | TEXT | For display in citations |
| document_url | TEXT | Full Outline URL |
| collection_name | TEXT | Outline collection |
| chunk_index | INTEGER | Position in document |
| chunk_text | TEXT | The actual text content |
| heading | TEXT | Nearest markdown heading (for anchor links) |
| content_hash | TEXT | SHA256 of chunk_text (dedup/update detection) |
| doc_version | INTEGER | Increments on each reindex |
| embedding | vector(768) | nomic-embed-text output |
| metadata | JSONB | Token count, etc. |

**Unique constraint:** `(document_id, doc_version, chunk_index)` prevents duplicate insertions.
**HNSW index** on embedding column for fast cosine similarity search.

### indexing_log
Tracks indexing jobs for observability.

## API Endpoints

All on the worker service (`autowiki-worker:8000`):

| Endpoint | Auth | What it does |
|----------|------|-------------|
| `GET /api/health` | None | Returns status + timestamp |
| `GET /api/stats` | None | Chunk count, document count, recent jobs |
| `POST /api/generate-wiki` | WORKER_SECRET | Takes conversation text, calls LLM, creates Outline page — or merges into an existing page on the same topic (v0.3 create-or-update) |
| `POST /api/webhook/outline` | WEBHOOK_SECRET | Receives Outline webhooks, triggers background indexing |
| `POST /api/retrieve` | WORKER_SECRET | Embeds query, searches pgvector, returns chunks + citations |
| `POST /api/reindex` | WORKER_SECRET | Reindexes all Outline documents (background task) |

Auth is Bearer token in the Authorization header. Two separate secrets: `WORKER_SECRET` (for Open WebUI functions) and `WEBHOOK_SECRET` (for Outline webhooks).

## Critical Constraints

Things that MUST NOT be changed without understanding the implications:

1. **Embedding dimensions are locked to 768.** The database schema, HNSW index, config validator, and embedding service all enforce this. Changing requires: drop all embeddings → alter column → rebuild HNSW index → full reindex. The `config.py` validator and `embeddings.py` runtime check will reject mismatches.

2. **pgcrypto extension is required.** `gen_random_uuid()` depends on it. The init SQL enables both `vector` and `pgcrypto` in the autowiki database.

3. **The unique constraint `uq_chunk_per_version`** on `(document_id, doc_version, chunk_index)` prevents duplicate chunk insertion. The indexer relies on this for idempotent reindexing.

4. **SQLAlchemy JSONB columns must use `default=dict` (callable), NOT `default={}`** — the latter creates a shared mutable object across all instances.

5. **Ollama may be remote.** The embedding service has retry logic (3 attempts, exponential backoff) because Ollama is on a different node via Tailscale. Don't assume local Ollama.

## Common Tasks

### Add a new API endpoint to the worker
Edit `services/worker/main.py`. Follow the existing pattern: Pydantic request/response models, `verify_secret()` dependency, background tasks for slow operations. Rebuild: `docker compose build autowiki-worker && docker compose up -d autowiki-worker`.

### Change the wiki page template
Edit the `WIKI_TEMPLATE_PROMPT` in `services/worker/wiki_generator.py`. The template uses markdown headings that become Outline sections.

### Change chunking behavior
Edit `services/worker/chunking.py`. The `chunk_size` (tokens) and `chunk_overlap` are configurable in `.env` via `config.py`. After changing chunk strategy, run a full reindex.

### Add a new Open WebUI function
Create a `.py` file in `openwebui-functions/`. Follow the existing patterns — `Tools` class for callable tools, `Filter` class for request/response interception. Paste into Open WebUI Admin → Functions. Both use Valves for config (worker URL, secrets).

### Run database migrations
For schema changes: write an idempotent SQL migration in `scripts/` (see `migrate-v2.sql` as example). Apply with: `docker exec -i autowiki-postgres psql -U autowiki_admin -d autowiki < scripts/migrate-vX.X.sql`.

### Full reindex
The worker has no host port — use `docker exec`:
```bash
docker exec autowiki-worker \
  curl -s -X POST http://localhost:8000/api/reindex \
  -H "Authorization: Bearer $(grep '^WORKER_SECRET=' .env | cut -d= -f2)"
```

### Check indexing status
```bash
docker exec autowiki-worker \
  curl -s http://localhost:8000/api/stats | python3 -m json.tool
```

### View worker logs
```bash
docker compose logs -f autowiki-worker
```

### Backup manually
```bash
/opt/autowiki-rag/scripts/backup.sh
```

## Environment Variables Reference

All in `.env`. The critical ones:

| Variable | Used by | Notes |
|----------|---------|-------|
| `OPENAI_API_KEY` | Worker, Open WebUI | OpenRouter API key |
| `OPENAI_API_BASE_URL` | Worker, Open WebUI | `https://openrouter.ai/api/v1` |
| `OLLAMA_BASE_URL` | Worker, Open WebUI | Tailscale IP of Ollama node |
| `OUTLINE_API_TOKEN` | Worker | Created in Outline Settings → API after first login |
| `WORKER_SECRET` | Worker | Shared with Open WebUI functions |
| `WEBHOOK_SECRET` | Worker | Shared with Outline webhook config |
| `SUMMARIZATION_MODEL` | Worker | OpenRouter model ID for wiki generation |
| `EMBEDDING_MODEL` | Worker | Must match what's pulled on Ollama node |
| `EMBEDDING_DIMENSIONS` | Worker | Locked to 768. Do not change. |
| `REINDEX_INTERVAL_HOURS` | Worker | Scheduled full reindex interval (0 = disabled, safety net for missed webhooks) |
| `WIKI_UPDATE_ENABLED` | Worker | Create-or-update on wiki generation (false = always create, v0.2 behavior) |
| `WIKI_MATCH_THRESHOLD` | Worker | Min cosine similarity to merge into an existing page (default 0.80) |
| `WIKI_MERGE_MAX_CHARS` | Worker | Existing pages larger than this get append mode instead of LLM merge |

## Version History

- **v0.3.1** (current): Post-review hardening — stale-match 404 falls back to create, title-match containment guard, skipped reindex visible in stats, structural merge sanity check, stateless save-suggestion dedup, semantic match reuses RetrievalService (HNSW-friendly), collections cache
- **v0.3**: Scheduled reindex safety net (advisory-locked, paginated), create-or-update wiki generation (semantic + title match, LLM merge with append/create fallbacks), proactive save suggestion in RAG filter, `.env.example`, SQLAlchemy reserved-`metadata` attribute fix
- **v0.2**: Networking refactor (Cloudflare Tunnel + Tailscale), pgcrypto fix, dimension locking, webhook auth, Ollama retry logic, Caddy simplification, chunk dedup constraint, mutable default fix
- **v0.1**: Initial implementation — full stack with local Ollama, self-signed TLS via Caddy

## Known Limitations

- Open WebUI doesn't have OIDC integration yet — login is separate from Authentik
- The webhook endpoint is Docker-internal only; external exposure needs Cloudflare Tunnel route
- Scheduled reindex is disabled by default (`REINDEX_INTERVAL_HOURS=0`) — enable it as a safety net for missed webhooks
- LLM merge (create-or-update) is guarded by structural checks but can still occasionally degrade a page — Outline's revision history allows recovery
- Single-user designed; multi-user would need per-user embedding namespaces
- Open WebUI functions must be pasted manually (no automated deployment)

## Files You Should NOT Edit Without Understanding Impact

- `scripts/init-databases.sql` — runs once on first postgres start. Changes don't apply retroactively. Write a migration instead.
- `database.py` Vector column dimensions — locked to 768, changing breaks the HNSW index
- `config.py` embedding_dimensions validator — intentionally restrictive
- `docker-compose.yml` network topology — services depend on Docker DNS names
