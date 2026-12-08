# Your own proxy in another container

For Nginx Proxy Manager, Traefik or similar. Paisa must trust the proxy's address when it sends `X-Forwarded-For`, and nobody else. There are two ways to connect; setup asks "How will your proxy container reach Paisa?" and you pick 1 or 2.

## Option 2: join Paisa's Docker network with a fixed IP (advanced)

Give the proxy a fixed address on Paisa's network and forward to `paisa-frontend:3000`. The address must be inside `172.28.0.0/16`, outside the dynamic pool Docker uses first, for example `172.28.255.240`.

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

## Option 1: through this server's port 3426 (simplest; works for Nginx Proxy Manager)

The proxy forwards to this server's LAN IP and port 3426, so Paisa sees the Docker gateway `172.28.0.1` and trusts it. Because the gateway is trusted, anything that reaches port 3426 directly can forge its client address, so port 3426 must not be reachable from other machines: block it in the firewall, or bind it to the host (`PAISA_BIND=127.0.0.1` in `.env`) if your proxy can reach it that way. Option 2 is stricter, because Paisa trusts one exact address.

Nginx Proxy Manager and Traefik both forward `X-Forwarded-For` by default. Behind Cloudflare, Traefik needs `forwardedHeaders.trustedIPs` set to the Cloudflare ranges, see [Cloudflare](cloudflare.md).

Setup asks which software you use ("Which proxy software?") and prints the matching block. When the container is attached to `paisa-network` the upstream is `paisa-frontend:3000`. Otherwise it is this server's LAN IP (setup lists the addresses it finds with `hostname -I`) and port `3426`. Never use `localhost` or `127.0.0.1` as the forward host: inside the proxy container that address is the proxy itself.

Nginx Proxy Manager, option 1 (published port): add a Proxy Host.

- Details tab: Domain Names = your domain, Scheme = `http`, Forward Hostname / IP = **this server's LAN IP** (for example `192.168.1.5`, from `hostname -I`), Forward Port = `3426`. Turn on "Websockets Support".
- SSL tab: choose a certificate and turn on "Force SSL". Without Cloudflare: "Request a new SSL Certificate" (Let's Encrypt). Behind Cloudflare: use Let's Encrypt with the DNS challenge (Cloudflare API token), or a Cloudflare Origin Certificate uploaded as a custom certificate, and set Cloudflare's SSL/TLS mode to Full (strict).

Nginx Proxy Manager, option 2 (attached to `paisa-network`): the same, with Forward Hostname / IP `paisa-frontend` and Forward Port `3000`.

Traefik (file provider; use `http://paisa-frontend:3000`, or the LAN IP and `3426`, as the server URL):

```
# dynamic configuration (file provider)
http:
  routers:
    paisa:
      rule: Host(`paisa.example.com`)
      entryPoints: [websecure]
      tls: {}
      service: paisa
  services:
    paisa:
      loadBalancer:
        servers:
          - url: http://paisa-frontend:3000
```

The nginx, Caddy and HAProxy blocks in [proxy-host.md](proxy-host.md) work the same way with that upstream in place of `127.0.0.1:3426`.
