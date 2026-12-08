# Your own proxy in another container

For Nginx Proxy Manager, Traefik or similar. Paisa must trust the proxy's address when it sends `X-Forwarded-For`, and nobody else. There are two ways to connect; setup asks "Is the proxy container attached to paisa-network with a fixed IP?".

## Yes: attach to paisa-network (recommended)

Give the proxy a fixed address on Paisa's network and forward to `frontend:3000`. The address must be inside `172.28.0.0/16`, outside the dynamic pool Docker uses first, for example `172.28.255.240`.

```yaml
# in the proxy's compose file
services:
  proxy:
    networks:
      paisa:
        ipv4_address: 172.28.255.240
networks:
  paisa:
    external: true
    name: paisa_paisa-network   # <project>_paisa-network: check with `docker network ls`
```

Enter exactly that IP when setup asks. Paisa trusts only that address, and the web UI is bound to `127.0.0.1:3426` so nothing else can reach it.

## No: the proxy uses the published port

The proxy forwards to `host:3426`, so Paisa sees the Docker gateway `172.28.0.1` and trusts it. Because the gateway is trusted, anything that reaches port 3426 directly can forge its client address, so port 3426 must not be reachable from other machines: block it in the firewall, or bind it to the host (`PAISA_BIND=127.0.0.1` in `.env`) if your proxy can reach it that way. Prefer the first option.

Nginx Proxy Manager and Traefik both forward `X-Forwarded-For` by default. Behind Cloudflare, Traefik needs `forwardedHeaders.trustedIPs` set to the Cloudflare ranges, see [Cloudflare](cloudflare.md).

Nginx Proxy Manager: add a Proxy Host, forward to `frontend` port `3000`, enable "Websockets Support" and SSL. Traefik: route to the `frontend` service on port `3000` over the shared network.
