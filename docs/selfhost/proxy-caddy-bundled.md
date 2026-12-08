# Bundled Caddy

Choose "caddy" and Paisa starts a Caddy container (compose profile `caddy`, fixed address `172.28.255.250`). It gets and renews a Let's Encrypt certificate for the host in your public URL. The web UI is then bound to `127.0.0.1:3426`, so the only way in is through Caddy.

What you do:

1. Point a DNS `A`/`AAAA` record for your domain at this server.
2. Open ports 80 and 443 (TCP) and 443 (UDP) on the server firewall. Nothing else may use them.
3. Use `https://your-domain` as the public URL when setup asks.

Behind Cloudflare, set SSL/TLS mode to "Full" until Caddy has its certificate, then "Full (strict)". After the start, setup checks the public URL and retries for up to 90 seconds while the certificate is issued; run `./setup.sh check` to repeat it.

Using the host name `localhost` gives a local test certificate that browsers distrust.

Rate limit limitation: Docker publishes Caddy's ports, and on Docker Desktop (macOS, Windows) and for IPv6 visitors on Linux every visitor then reaches Caddy as the Docker gateway `172.28.0.1`. Paisa cannot tell them apart, so for requests that arrive as the gateway it skips the per-IP login limit and logs a warning once (one shared limit would let anyone lock out everyone). IPv4 visitors on a Linux host keep their own limit. Putting Cloudflare in front (see [Cloudflare](cloudflare.md)) restores per-visitor limits for all of them.

Check it: `docker compose ps` shows `paisa-caddy`; `docker compose logs caddy` shows certificate issuing. The setup is in `Caddyfile` at the repo root and in `.env` (`PAISA_DOMAIN`, `CADDY_TRUSTED_PROXIES`).
