# Your own proxy on this host

Choose "host" when nginx, Caddy or HAProxy runs on the same machine as Docker. Setup binds the web UI to `127.0.0.1:3000` and trusts `X-Forwarded-For` from `172.28.0.1`, the address a host process has inside `paisa-network`.

Point the proxy at `127.0.0.1:3000`, and make sure it sends `X-Forwarded-For`.

nginx (it does not add it by default):

```nginx
server {
    listen 443 ssl;
    server_name paisa.example.com;
    # ssl_certificate ... (for example from certbot)
    location / {
        proxy_pass http://127.0.0.1:3000;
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
    reverse_proxy 127.0.0.1:3000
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
backend paisa
    option forwardfor
    server app 127.0.0.1:3000
```

If the proxy runs elsewhere (another machine, a VM), choose "custom" and enter its IP.
