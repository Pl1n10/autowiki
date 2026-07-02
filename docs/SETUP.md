# AutoWiki RAG — Setup Guide (v2)

## Prerequisites

- Ubuntu Server 24.04 VM on Proxmox (4 vCPU, 16 GB RAM, 256 GB SSD)
- Docker Engine + Docker Compose v2
- Tailscale installed on the host (`tailscale up`)
- Ollama running on a remote node (reachable via Tailscale)
- (Optional) Cloudflare Tunnel for external access

### Networking Overview

Three layers handle different access patterns:

| Layer | Role | What it does |
|-------|------|-------------|
| **Cloudflare Tunnel** | External access | Terminates TLS, routes public domains to Caddy :80 on the VM |
| **Tailscale** | Private connectivity | Runs on the VM host (not Docker). Connects to Ollama on GPU node, allows direct access from your devices |
| **Docker network** | Service isolation | All services communicate internally. No application ports exposed to the host except Caddy :80 |

The worker API, PostgreSQL, Redis, and all other services are only reachable within the Docker network. Caddy is the single entry point for HTTP traffic.

---

## Step 1: Install Docker

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
newgrp docker
docker compose version
```

## Step 2: Install Tailscale (Host)

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
# Verify: can you reach your Ollama node?
curl http://100.x.x.x:11434/api/tags
```

## Step 3: Clone / Copy the Project

```bash
sudo mkdir -p /opt/autowiki-rag
sudo chown $USER:$USER /opt/autowiki-rag
cd /opt/autowiki-rag
# Copy all project files here
```

## Step 4: Configure Environment

```bash
cd /opt/autowiki-rag
cp .env.example .env

# Generate secrets
sed -i "s/CHANGE_ME_pg_super_secret_2024/$(openssl rand -hex 24)/" .env
sed -i "0,/CHANGE_ME_run_openssl_rand_hex_32/s//$(openssl rand -hex 32)/" .env
sed -i "0,/CHANGE_ME_run_openssl_rand_hex_32/s//$(openssl rand -hex 32)/" .env
sed -i "s/CHANGE_ME_run_openssl_rand_hex_64/$(openssl rand -hex 64)/" .env
sed -i "s/CHANGE_ME_shared_secret_for_worker_api/$(openssl rand -hex 32)/" .env
sed -i "s/CHANGE_ME_webhook_secret/$(openssl rand -hex 32)/" .env
sed -i "s/CHANGE_ME_initial_admin_password/$(openssl rand -hex 16)/" .env

# MANUAL edits required:
nano .env
# → Set OPENAI_API_KEY (your OpenRouter key)
# → Set OLLAMA_BASE_URL (your Tailscale Ollama IP, e.g. http://100.64.0.5:11434)
# → Set OUTLINE_URL to your actual URL (Cloudflare Tunnel domain or internal)

chmod 600 .env
```

## Step 5: DNS / Hosts Configuration

**For Cloudflare Tunnel (external):** Configure tunnel routes in Cloudflare dashboard
pointing `chat.yourdomain.com`, `wiki.yourdomain.com`, `auth.yourdomain.com` to
`http://localhost:80`. When Cloudflare Tunnel is active, public DNS handles resolution
and no `/etc/hosts` entries are needed on client machines.

**For local/Tailscale access (without Cloudflare):** Add to `/etc/hosts` on your client machine:

```
<VM-TAILSCALE-IP>  chat.autowiki.lan wiki.autowiki.lan auth.autowiki.lan api.autowiki.lan
```

> **Note:** These `/etc/hosts` entries are primarily for local testing or direct Tailscale
> access before Cloudflare Tunnel is configured. Once your tunnel is running with public
> DNS, the hosts file becomes an optional fallback for accessing services when Cloudflare
> is unreachable.

## Step 6: Create Backup Directory

```bash
sudo mkdir -p /data/backups
sudo chown $USER:$USER /data/backups
```

## Step 7: Pull Embedding Model on Remote Ollama

```bash
# On your Ollama node (or via Tailscale):
ssh ollama-node
ollama pull nomic-embed-text
```

## Step 8: Launch Stack

```bash
cd /opt/autowiki-rag

# Start infrastructure first
docker compose up -d postgres redis
sleep 10  # Wait for postgres init

# Start everything
docker compose up -d

# Verify
docker compose ps
```

## Step 9: Configure Authentik (First Time)

1. Access `http://auth.autowiki.lan` (or via Cloudflare Tunnel)
2. Log in: `akadmin` / password from `.env`
3. Create OAuth2/OIDC Provider for Outline:
   - Client ID: `outline`
   - Client Secret: copy to `.env` as `OUTLINE_OIDC_CLIENT_SECRET`
   - Redirect URI: `https://wiki.yourdomain.com/auth/oidc.callback`

> **⚠ Redirect URI must exactly match your `OUTLINE_URL`.**
> The scheme (`https://`), domain, and path must all match. If `OUTLINE_URL` in `.env`
> is `https://wiki.example.com`, the redirect URI must be `https://wiki.example.com/auth/oidc.callback`.
> A mismatch causes login loops or "invalid redirect" errors from Authentik.

4. Create Application → link to Provider
5. Update `.env` and restart:
   ```bash
   docker compose restart outline
   ```

## Step 10: First Login to Outline

1. Go to `wiki.autowiki.lan` → "Continue with Authentik"
2. Settings → API → Create Token
3. Copy to `.env` as `OUTLINE_API_TOKEN`
4. `docker compose restart autowiki-worker`

## Step 11: First Login to Open WebUI

1. Go to `chat.autowiki.lan`
2. First registration = admin account
3. Verify OpenRouter models appear

## Step 12: Install Open WebUI Functions

### Generate Wiki Tool (Phase 1)

1. Open WebUI → Admin → Functions → Add Function
2. Paste `openwebui-functions/generate_wiki_tool.py`
3. Set Valves:
   - `worker_api_url`: `http://autowiki-worker:8000`
   - `worker_secret`: same as `WORKER_SECRET` in `.env`
4. Enable globally

### RAG Filter (Phase 3 — enable later)

1. Add Function → paste `openwebui-functions/rag_filter.py`
2. Same Valve config
3. Leave `enabled: false` until indexing works

## Step 13: Configure Outline Webhooks (Phase 2)

1. Outline → Settings → Webhooks → Add
2. URL: `http://autowiki-worker:8000/api/webhook/outline`
3. Authorization header:
   - **Docker-internal only (MVP):** Optional — the webhook is not reachable from outside Docker. Setting it provides defense-in-depth.
   - **Exposed via Cloudflare Tunnel:** Required. Set `Authorization: Bearer <WEBHOOK_SECRET>` in Outline's webhook config and ensure `WEBHOOK_SECRET` is set in `.env`.
4. Events: `documents.create`, `documents.update`, `documents.publish`, `documents.delete`

## Step 14: Initial Index

The worker service is only reachable within the Docker network — it does not bind any port to the host.

### Primary method — works regardless of proxy or Cloudflare configuration

```bash
cd /opt/autowiki-rag

# Extract WORKER_SECRET from .env
WORKER_SECRET=$(grep '^WORKER_SECRET=' .env | cut -d= -f2)

# Trigger full reindex via docker exec
docker exec autowiki-worker \
  curl -s -X POST http://localhost:8000/api/reindex \
  -H "Authorization: Bearer ${WORKER_SECRET}"

# Check status
docker exec autowiki-worker \
  curl -s http://localhost:8000/api/stats | python3 -m json.tool
```

### Optional — verifies reverse proxy routing end-to-end

If Caddy is running and you have a Host header route for `api.*`, you can test through the proxy. This is useful to confirm the full request path works (Cloudflare → Caddy → Worker):

```bash
cd /opt/autowiki-rag
WORKER_SECRET=$(grep '^WORKER_SECRET=' .env | cut -d= -f2)

curl -s -X POST http://127.0.0.1/api/reindex \
  -H "Host: api.autowiki.lan" \
  -H "Authorization: Bearer ${WORKER_SECRET}"
```

Replace `api.autowiki.lan` with your actual domain if using Cloudflare Tunnel.

## Step 15: Enable RAG (Phase 3)

1. Open WebUI → Functions → AutoWiki RAG → set `enabled: true`
2. Test by asking about something in your wiki

## Step 16: Backup Cron

```bash
echo "0 3 * * * /opt/autowiki-rag/scripts/backup.sh >> /var/log/autowiki-backup.log 2>&1" | crontab -
/opt/autowiki-rag/scripts/backup.sh  # test
```

## Step 17: Cloudflare Tunnel (Optional)

```bash
# Install cloudflared
curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb -o /tmp/cloudflared.deb
sudo dpkg -i /tmp/cloudflared.deb

# Authenticate and create tunnel
cloudflared tunnel login
cloudflared tunnel create autowiki

# Configure routes in ~/.cloudflared/config.yml:
# tunnel: <TUNNEL-ID>
# credentials-file: /root/.cloudflared/<TUNNEL-ID>.json
# ingress:
#   - hostname: chat.yourdomain.com
#     service: http://localhost:80
#   - hostname: wiki.yourdomain.com
#     service: http://localhost:80
#   - hostname: auth.yourdomain.com
#     service: http://localhost:80
#   - service: http_status:404

# Run as service
sudo cloudflared service install
sudo systemctl start cloudflared
```

---

## Verification Checklist

| Step | Check | Command |
|------|-------|---------|
| Docker | All containers running | `docker compose ps` |
| Tailscale | Can reach Ollama | `curl http://100.x.x.x:11434/api/tags` |
| Caddy | HTTP routing works | `curl -H "Host: chat.autowiki.lan" http://127.0.0.1` |
| Authentik | Login page loads | Browser: `auth.autowiki.lan` |
| Outline | Can create a page | Browser: `wiki.autowiki.lan` |
| Open WebUI | Can chat with LLM | Browser: `chat.autowiki.lan` |
| Worker | Health check | `docker exec autowiki-worker curl -s http://localhost:8000/api/health` |
| Embedding | Model reachable | `docker compose logs autowiki-worker` (look for "Embedding model ready") |
| Wiki Gen | Create test page | Use "Generate Wiki Page" tool in chat |
| Webhook | Fires on edit | Edit an Outline page, check `docker compose logs -f autowiki-worker` |
| RAG | Context injected | Ask about indexed content in Open WebUI |
