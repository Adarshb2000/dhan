# Self-hosting guides

`install.sh` (or `./setup.sh`) asks a few questions and links the guide for each answer. Everything here is what you do outside Paisa.

- Public HTTPS and the real client IP (used by the login rate limit):
  - [Cloudflare](cloudflare.md)
  - [Bundled Caddy](proxy-caddy-bundled.md)
  - [Your own proxy on this host](proxy-host.md) (nginx, Caddy, HAProxy)
  - [Your own proxy in Docker](proxy-docker.md) (Nginx Proxy Manager, Traefik)
  - [No proxy](proxy-none.md)
- AI models:
  - [Local LLM](llm-local.md)
  - [Remote LLM](llm-remote.md)
- Email forwarding into the Inbox:
  - [Receive mail on this server](mail-local.md)
  - [Cloudflare Email Worker](mail-cloudflare.md)
  - [Forward from Gmail or Outlook](mail-forwarding.md) (for users)
- [Backups](backups.md)

Answers live in `.env`. Run `./setup.sh` again to see them, change them or update Paisa.

## Detection

After the public URL, setup resolves your domain and checks whether every address is inside Cloudflare's ranges. If so, the Cloudflare question defaults to yes ("Detected: the domain points to Cloudflare. Behind the Cloudflare proxy?"); otherwise it defaults to no. If the domain does not resolve yet, setup warns and carries on. It never contacts the domain or a third-party "what is my IP" service. The reverse proxy is always asked, never guessed. Without a terminal, detection is off unless `PAISA_DETECT=1`, and explicit `PAISA_*` answers always win. `PAISA_DETECT=0` turns it off.
