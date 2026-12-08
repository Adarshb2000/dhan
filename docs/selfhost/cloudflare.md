# Cloudflare

Answer "yes" to "behind the Cloudflare proxy" when the DNS record for your domain has the orange cloud on. Setup detects this when your domain already resolves to Cloudflare addresses.

What setup does: it downloads Cloudflare's published IP ranges (`https://www.cloudflare.com/ips-v4` and `ips-v6`) into `TRUSTED_PROXIES_CF`. Paisa then trusts `X-Forwarded-For` from those ranges and from your own proxy, and reads the visitor's address from it, so the login rate limit sees the visitor. If the download fails, setup uses a built-in copy of the list and warns. Re-run `./setup.sh` and choose "change answers" now and then to refresh it.

What you do:

1. In Cloudflare, add the DNS record for your domain pointing at this server, orange cloud on.
2. Cloudflare only proxies certain ports (443 and 80 among them, not 3426). Run a proxy on 443: the bundled Caddy is the simplest. With no reverse proxy, visitors cannot reach Paisa through Cloudflare.
3. SSL/TLS mode: "Full (strict)" when the origin has a valid certificate. With the bundled Caddy use Full or Full (strict), never Flexible (Flexible causes a redirect loop).
4. Open ports 80 and 443 on the server firewall.

Your proxy must pass the visitor address on `X-Forwarded-For`:

- Bundled Caddy: configured by setup (it trusts the Cloudflare ranges).
- nginx and Nginx Proxy Manager with `proxy_add_x_forwarded_for`, and HAProxy with `option forwardfor`: nothing to do, they append the peer to the header Cloudflare sent.
- Caddy on the host: by default Caddy replaces the header with the Cloudflare address. Trust the ranges: `{ servers { trusted_proxies static <ranges from TRUSTED_PROXIES_CF, space separated> } }` at the top of the Caddyfile.
- Traefik: set `forwardedHeaders.trustedIPs` on the entrypoint to the Cloudflare ranges (`--entrypoints.websecure.forwardedHeaders.trustedIPs=...`).

Limit of trusting Cloudflare: the Cloudflare ranges also contain other customers' servers (for example Workers). Anyone using Cloudflare can send requests to your origin from those ranges with any `X-Forwarded-For` they like, which lets them pick their own rate-limit key. To close that, enable Authenticated Origin Pulls (mTLS) on your proxy, or use a Cloudflare Tunnel. Allowing ports 80/443 in the firewall only from the Cloudflare ranges blocks direct access to your server, but it does not stop this spoofing, because the other customers' traffic comes from the same ranges. Only Authenticated Origin Pulls or a Tunnel close it.
