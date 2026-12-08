# No reverse proxy

Paisa listens on port 3426 over plain HTTP. Open that port (`PAISA_PORT`) on the firewall to reach it from other machines. Fine for a home network or localhost. Do not expose it to the internet this way: logins and data cross the network unencrypted. Prefer the [bundled Caddy](proxy-caddy-bundled.md).

Rate limit: with no proxy Paisa limits failed logins per client address. Visitors on Docker Desktop (macOS, Windows), and IPv6 visitors on Linux forwarded by Docker, all appear as the Docker gateway `172.28.0.1`. One shared limit would let anyone lock everyone out, so the per-IP limit is skipped for that address and the backend logs a warning once. Clients on a Linux host over IPv4 keep their own limit.
