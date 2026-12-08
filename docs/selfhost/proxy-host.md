# Your own proxy on this host

Choose "host" when nginx, Caddy or HAProxy runs on the same machine as Docker. Setup binds the web UI to `127.0.0.1:3426` and trusts `X-Forwarded-For` from `172.28.0.1`, the address a host process has inside `paisa-network`.

Point the proxy at `127.0.0.1:3426`, and make sure it sends `Host`, `X-Forwarded-For` and `X-Forwarded-Proto`. Setup asks which software you use and prints the block below for it (with your domain), then checks the result with `./setup.sh check`.

nginx (it does not add it by default; for an http URL setup prints `listen 80;` instead of `listen 443 ssl;` and omits the certificate comment):

```nginx
server {
    listen 443 ssl;
    server_name paisa.example.com;
    # ssl_certificate ... (for example from certbot)
    location / {
        proxy_pass http://127.0.0.1:3426;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 25m;
    }
}
```

Caddy (sends it by default):

```
paisa.example.com {
    reverse_proxy 127.0.0.1:3426
}
```

Behind Cloudflare, Caddy would replace the header with the Cloudflare address. Add this at the top of the Caddyfile, with the ranges from `TRUSTED_PROXIES_CF` in `.env` (space separated):

```
{
    servers {
        trusted_proxies static 173.245.48.0/20 103.21.244.0/22 ...
    }
}
```

HAProxy (add `option forwardfor`):

```
# in your https frontend: use_backend paisa if { hdr(host) -i paisa.example.com }
backend paisa
    option forwardfor
    http-request set-header X-Forwarded-Proto https
    server app 127.0.0.1:3426
```

Traefik (file provider; it sends the headers by default). Behind Cloudflare, set `forwardedHeaders.trustedIPs` on the entrypoint to the ranges in `TRUSTED_PROXIES_CF` in `.env`:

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
          - url: http://127.0.0.1:3426
```

If the proxy runs elsewhere (another machine, a VM), choose "custom" and enter its IP.
