# Phase 14: prebuilt images, port 3426, origin set-up and check

Owner decisions (2026-12-08). The casino moves to Phase 15. Released as v1.2.0.

## 14.1 Prebuilt images, deploy bundle, port 3426

- **Images.** On every `v*` tag, a GitHub Actions workflow builds and pushes multi-arch images (linux/amd64, linux/arm64):
  - `ghcr.io/adarshb2000/dhan-backend:<tag>`, which also serves ai-worker and mail;
  - `ghcr.io/adarshb2000/dhan-frontend:<tag>`.
- **Deploy bundle.** The same workflow attaches `paisa-deploy.tar.gz` and `paisa-deploy.tar.gz.sha256` to the GitHub release. The bundle contains `docker-compose.yml`, `docker-compose.gpu.yml`, `setup.sh`, `nginx-real-ip.sh`, `Caddyfile` and `.env.example`, all built from the tag.
- **Production compose.** `docker-compose.yml` uses `image:` only, from `PAISA_IMAGE_PREFIX` (default `ghcr.io/adarshb2000/dhan`) and `PAISA_VERSION` (the tag). Building from source moves to `docker-compose.dev.yml`.
- **Installer.** `install.sh` needs only Docker and curl, not git:
  1. download the bundle for the tag;
  2. verify its SHA-256;
  3. unpack into `PAISA_DIR`;
  4. hand over to `setup.sh`.
- **Updating.** Setup's "update" option downloads the bundle of the requested tag, replaces those files (never `.env`), sets `PAISA_VERSION`, then runs `docker compose pull` and `up -d`.
- **Port.** The app is published on host port 3426 (`PAISA_PORT`, default 3426) and the default URL is `http://localhost:3426`. Inside Docker, port 3000 is unchanged.
- **Owner steps,** in `publishing.md`: push a tag; on the first release, set both GHCR packages to Public; and a manual `buildx --push` route as fallback.

## 14.2 Origin set-up before the check

1. **Questions, in order:** public URL, proxy type, Cloudflare.
2. **Instructions for that combination.** Setup prints the DNS record to create, the Cloudflare settings (orange cloud, SSL "Full"), and a ready config block for the chosen proxy that forwards to `127.0.0.1:3426` with `Host` and `X-Forwarded-For`. It then waits for Enter.
3. **Reachability check.** A temporary nginx container answers a random token on a one-off path, on 3426, or on 80 for the bundled Caddy. Setup requests `<public URL>/<path>` and reports one of:
   - the domain doesn't resolve to this server;
   - nothing is forwarded;
   - a TLS error;
   - wrong content;
   - success.

   It also reports whether `X-Forwarded-For` arrived. The user can retry, skip or change answers.
4. The test container is removed, and the real stack starts. The check is skipped for localhost URLs and in non-interactive mode unless `PAISA_CHECK_ORIGIN=1`.
