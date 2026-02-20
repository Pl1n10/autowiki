# AutoWiki RAG — Security Notes (v2)

## Network Architecture

```
Internet → Cloudflare Tunnel → caddy:80 → services (Docker internal)
Tailscale (host) → Ollama remote node
```

### What's exposed

| Interface | Binding | Who accesses it |
|-----------|---------|-----------------|
| Caddy :80 | 0.0.0.0:80 | Cloudflare Tunnel, Tailscale clients |
| Postgres :5432 | 127.0.0.1:5432 | Host-local only (backups, debug) |
| Everything else | Docker internal | Inter-service only |

### What's NOT exposed
- No service ports bound to public interfaces except Caddy
- Redis, Authentik, Outline, OpenWebUI — all Docker-internal only
- Worker API — Docker-internal only (Caddy proxies if external access needed)

## Authentication

| Service | Auth method |
|---------|-------------|
| Outline | Authentik OIDC |
| Open WebUI | Built-in (first user = admin) |
| Worker API | `Authorization: Bearer WORKER_SECRET` |
| Webhook endpoint | `Authorization: Bearer WEBHOOK_SECRET` |
| Cloudflare Tunnel | Cloudflare Access (optional, recommended) |

### Webhook Security

**MVP (Docker-internal):** Outline sends webhooks to `http://autowiki-worker:8000/api/webhook/outline`
over the Docker bridge network. `WEBHOOK_SECRET` provides defense-in-depth.

**To expose externally later:**
1. Set a strong `WEBHOOK_SECRET` in `.env`
2. Add a Cloudflare Tunnel route for `api.yourdomain.com`
3. Configure Outline webhook URL to `https://api.yourdomain.com/api/webhook/outline`
4. Set `Authorization: Bearer <WEBHOOK_SECRET>` in Outline's webhook config
5. Optionally add Cloudflare Access policy for the `/api/webhook/outline` path

## Secrets Management

- All secrets in `.env` file (chmod 600, never committed to git)
- No secrets baked into Docker images
- `WORKER_SECRET` and `WEBHOOK_SECRET` are separate (different audiences)
- API keys (OpenRouter) passed as environment variables only

## Tailscale Considerations

- Tailscale runs on the host, not in Docker
- Docker containers reach Tailscale IPs via `host.docker.internal:host-gateway`
- Ollama traffic between nodes is encrypted by Tailscale (WireGuard)
- No additional TLS needed for Ollama endpoint within Tailnet

## Checklist After Setup

```
[ ] .env has chmod 600
[ ] All CHANGE_ME placeholders replaced
[ ] Authentik admin password is strong
[ ] OpenRouter API key has spending limits set
[ ] WEBHOOK_SECRET is set (even for Docker-internal)
[ ] Cloudflare Tunnel configured (if using external access)
[ ] Cloudflare Access policy set (recommended)
[ ] No unexpected ports in: docker compose ps
[ ] Backup script tested
[ ] Proxmox firewall: only allow 80/443 from Cloudflare + Tailscale
```
