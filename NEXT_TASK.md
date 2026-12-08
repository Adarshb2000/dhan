# NEXT_TASK.md — Phase 11.1: One-command install, proxy-aware client IP, setup questions

> Ephemeral. Overwritten on every handoff. Read `PROJECT_STATE.md` first. Phase 11 (`b82532e`) added `setup.sh`, the production `docker-compose.yml`, the login rate limiter (`backend/app/auth/ratelimit.py`), uvicorn `--proxy-headers`, and `nginx.conf` `real_ip` from `172.28.0.1`. Read those, plus `README.md` §Self-hosting and `.env.example`.

## Setup

Work in `.worktrees/phase-11-1` on branch `phase-11-1`, created from `main` with `git worktree add .worktrees/phase-11-1 -b phase-11-1 main`.

- **Backend:** create the venv first: `cd backend && python3.12 -m venv .venv && .venv/bin/pip install -q -r requirements.txt -r requirements-dev.txt`. Then `.venv/bin/pytest -q` against `localhost:5432` (`paisa_test`). Before EVERY pytest invocation wait until `pgrep -f 'bin/[p]ytest'` is empty.
- **Frontend:** `npm ci && npm run build`.
- **Docker:** you may run `docker compose config` with throwaway env files to check the compose files. Do not run `up`, `build` or anything that starts containers or touches the running `paisa-*` stack.
- **Dependencies:** no new Python or npm runtime dependencies. The bundled Caddy uses the official `caddy:2-alpine` image; pin it by digest the way `llm` is pinned, if you can resolve the digest without pulling. Otherwise pin the tag `caddy:2.8-alpine` and say so.

## Owner decisions (2026-12-08)

- One command installs and runs everything: `curl -fsSL https://raw.githubusercontent.com/<owner>/paisa/<ref>/install.sh | sh`. The repo will be public on GitHub. The owner sets up GitHub, so keep the repo URL in one variable at the top of `install.sh` (`PAISA_REPO`, placeholder `https://github.com/OWNER/paisa.git`) and allow overrides via env `PAISA_REPO` / `PAISA_REF`.
- The script asks every question, stores each answer in `.env`, and prints a link to a pre-written guide in the repo (`docs/selfhost/*.md`) for anything the user must do outside paisa.
- **Client IP for rate limiting** comes from two questions:
  - "Is the site behind the Cloudflare proxy?" (yes/no)
  - "Which reverse proxy is in front of paisa?"
  - **If none:** the limiter keys on the address the request came from. **If Cloudflare and/or a reverse proxy:** trust forwarded headers only from those hops.

## Rulings

- **I1. Trusted proxies, one setting.**
  - **`.env` keys:**
    - `PROXY_MODE` = `none` | `caddy` (bundled) | `host` (own proxy on this host) | `docker` (own proxy in another container) | `custom`.
    - `TRUSTED_PROXIES`: comma-separated IPs/CIDRs.
    - `BEHIND_CLOUDFLARE` = `true` | `false`.
  - **What `setup.sh` derives:**
    - `none`: `TRUSTED_PROXIES` empty.
    - `caddy`: the bundled Caddy's fixed address `172.28.0.10`.
    - `host`: the gateway `172.28.0.1`.
    - `docker`: ask the user for the proxy container's IP or subnet. Default to the gateway, and explain in the guide how to attach the proxy to `paisa-network` instead.
    - `custom`: ask for IPs/CIDRs.
  - **Cloudflare:** when `BEHIND_CLOUDFLARE=true`, the script downloads `https://www.cloudflare.com/ips-v4` and `https://www.cloudflare.com/ips-v6`, validates each line as a CIDR, and writes them to `TRUSTED_PROXIES_CF`. On download failure it falls back to a list embedded in the script (current ranges, with a comment saying when they were copied) and warns.
  - **nginx** gets its trust list from the env at container start, via the official image's `/etc/nginx/templates/*.template` envsubst support.
    - Turn the `real_ip` part into a generated include: a small entrypoint script in `/docker-entrypoint.d/` writes `set_real_ip_from` lines from `TRUSTED_PROXIES` plus `TRUSTED_PROXIES_CF`, validating each entry against an IPv4/IPv6 CIDR regex and skipping invalid ones with a warning.
    - With an empty list, write no `set_real_ip_from`. nginx then passes the real peer address as `X-Forwarded-For` to the backend.
    - Keep `real_ip_header X-Forwarded-For; real_ip_recursive on;`.
    - Cloudflare also appends to `X-Forwarded-For`, so the recursive walk through trusted hops reaches the client.
  - **Bundled Caddy:** in its Caddyfile, when `BEHIND_CLOUDFLARE=true`, set `servers { trusted_proxies static <cf ranges> }` so Caddy keeps the client address in `X-Forwarded-For`.
  - **uvicorn** stays `--forwarded-allow-ips` = the paisa-network subnet. Only nginx (and the bundled Caddy) talk to the backend inside it, and the backend is not published in production.
- **I2. Limiter fallback.** When the resolved client IP equals the paisa-network gateway (`172.28.0.1`, configurable as `DOCKER_GATEWAY_IP`) and `PROXY_MODE=none`, skip the per-IP rate limit for that request and log a warning once per process. With no proxy, visitors on Docker Desktop and IPv6 visitors through docker-proxy all appear as the gateway, so one shared bucket would let anyone lock everyone out. Test both branches.
- **I3. Bundled Caddy (compose profile `caddy`).**
  - **Service `caddy`:**
    - `ipv4_address: 172.28.0.10` on `paisa-network`;
    - ports `80:80`, `443:443` and `443:443/udp`;
    - volumes `caddy_data` and `caddy_config`;
    - a `Caddyfile` generated from env. It is either a tiny template rendered by Caddy's own `{$ENV}` placeholders, which Caddy supports natively and is preferred, or one written by `setup.sh`.
    - The site address is `PAISA_DOMAIN`, with `reverse_proxy frontend:3000`.
  - With the `caddy` profile, the frontend should not be published. Use `PAISA_BIND=127.0.0.1`, written by `setup.sh`.
  - The `--profile` value comes from `COMPOSE_PROFILES` in `.env`, so a plain `docker compose up -d` later starts the same set.
- **I4. Health and `--wait`.** Add healthchecks so `docker compose up -d --wait` works:
  - backend: GET `/health`;
  - frontend: nginx serves `/`;
  - ai-worker: can be "process alive" or none, if `--wait` tolerates it; check compose semantics and document the choice.
  - Use what is in the images (`wget` in alpine, python in backend). No new packages.
- **I5. `setup.sh` becomes the complete installer-runner** (POSIX `sh`, idempotent, never prints secrets).
  - Prompts read from `/dev/tty`, so they work under `curl | sh`. With no tty, use the defaults or existing `.env` values, and fail clearly if a required answer is missing.
  - **Preflight:**
    - `docker` installed and the daemon reachable;
    - `docker compose` v2.17 or later (for `--wait`);
    - `openssl` present.
    - On failure, print the exact problem and a link to Docker's install page.
  - **Questions, in order.** Each stores its answer in `.env` and prints the matching guide path/URL (built from `PAISA_REPO` and `PAISA_REF` when they are set, otherwise the relative `docs/selfhost/...` path):
    1. Public URL, which becomes `CORS_ORIGINS` and `PAISA_DOMAIN` (host part).
    2. "Is the site behind the Cloudflare proxy?" Guide: `docs/selfhost/cloudflare.md`.
    3. "Which reverse proxy?", with the I1 options:
       - bundled Caddy: guide `proxy-caddy-bundled.md`;
       - own on this host: `proxy-host.md`, covering nginx, Caddy and HAProxy snippets;
       - Docker NPM/Traefik: `proxy-docker.md`;
       - none: `proxy-none.md`, which explains the I2 limit.
    4. "Run the local LLM on this machine (needs about 4 GB RAM, downloads about 2.5 GB once)?"
       - **Yes:** add the `llm` profile and set the `openai_compat` and `vlm` OCR values exactly as the commented block in `.env.example` shows. Guide: `llm-local.md`.
       - **No:** ask for the OpenAI-compatible base URL, the API key (hidden input) and the model name. Set `LLM_BACKEND=openai_compat`; OCR stays the default. Guide: `llm-remote.md`.
    5. Admin password (hidden; blank = random), as now.
    6. Keep the Phase 12 marker comment for the mail question.
  - **Re-runs** show the current answers and offer:
    1. keep and restart;
    2. change answers;
    3. update (`git pull` of the pinned ref when it is a git checkout) and restart.
    - Never change `POSTGRES_PASSWORD` or `DATABASE_URL` of an existing `.env`.
  - **Quoting:** user-entered values (URL, API key, model, admin password) are written single-quoted and reject `'` or a newline, as now.
  - **Run:** `docker compose up -d --build --wait` with `COMPOSE_PROFILES` from `.env`. On failure, print `docker compose ps` and the last 50 lines of the failing service's logs, then exit non-zero.
  - **On success, print:**
    - the URL;
    - username `admin` and the generated password, read from the backend logs banner, only on first install;
    - "you must change it at first login";
    - the guides relevant to the answers.
- **I6. `install.sh`** (repo root, POSIX `sh`), the `curl | sh` entry point.
  - Preflight `git`, or fall back to downloading the GitHub tarball of `PAISA_REF` with `curl` and `tar`.
  - Clone or update into `${PAISA_DIR:-$HOME/paisa}` at `PAISA_REF` (default: a tag variable `PAISA_DEFAULT_REF`, placeholder `main` with a comment telling the owner to pin it to a release tag).
  - Then `exec sh ./setup.sh </dev/tty`.
  - Refuses to run as root unless `PAISA_ALLOW_ROOT=1`. Docker group membership is enough; if docker needs sudo, say so.
  - The whole body is wrapped in a function called on the last line, so a truncated download cannot run a partial script.
- **I7. Docs.**
  - `docs/selfhost/` gets these files:
    - `README.md` (index);
    - `cloudflare.md`;
    - `proxy-caddy-bundled.md`, `proxy-host.md`, `proxy-docker.md`, `proxy-none.md`;
    - `llm-local.md`, `llm-remote.md`;
    - `backups.md`: DB dump command; keep `.env` and `SECRETS_KEY` apart from DB backups.
  - Each is short and task-focused: what to do outside paisa, with copy-paste snippets.
    - `proxy-host.md` shows that nginx needs `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`, that Caddy and HAProxy (`option forwardfor`) send it by default, and that the proxy should target `127.0.0.1:3000`.
    - `proxy-docker.md` covers NPM and Traefik: attach to `paisa-network`, or enter its IP; both forward XFF by default.
  - The main README's Self-hosting section becomes the one-liner, a "download, read, then run" alternative, and a link to `docs/selfhost/README.md`. Mention that the `curl | sh` URL should be pinned to a tag.
- **I8. Tests.**
  - **Backend:** the I2 skip/no-skip cases, and the limiter keying on the forwarded IP when it comes from a trusted proxy (existing tests may cover part).
  - **nginx entrypoint script:** test it with plain `sh` in a temp dir by exporting the env vars and asserting the generated include. Invalid entries are skipped, and an empty list gives no `set_real_ip_from`. A small Python test that runs the script with `subprocess` is fine.
  - **`setup.sh`:**
    - add a non-interactive mode for tests (`PAISA_NONINTERACTIVE=1` plus env answers such as `PAISA_PROXY_MODE` and `PAISA_LLM=remote`);
    - test that `.env` gets the right keys for at least: none / no CF / remote LLM, and caddy / CF (with a stubbed CF download via `PAISA_CF_IPS_FILE`) / local LLM;
    - test that a re-run keeps the DB password;
    - skip the final `docker compose up` via `PAISA_SKIP_UP=1`.
  - **Static checks:** `sh -n` and `dash -n` on both scripts, and `docker compose config` for profiles none, caddy and llm with throwaway env.
  - The full suite stays green.

## Out of scope

- Mail (Phase 12).
- Publishing to GitHub; the owner does that.
- Kubernetes, Windows-native install (WSL is fine), and automatic OS package installation.

## Done when

- All I-rulings are implemented and tested.
- `pytest -q` is green and `npm run build` is clean.
- Both scripts pass `sh -n` and `dash -n`.
- Report the files changed, the test summary line, and deviations with reasons.

- **I9. Cloudflare detection only.** After the Public URL question, `setup.sh` resolves the host (getent/dig/python3/nslookup) and checks that every address is inside the Cloudflare ranges (same list as I1). If so, the Cloudflare question defaults to Yes ("Detected: the domain points to Cloudflare. Behind the Cloudflare proxy? [Y/n]"); otherwise it defaults to No. An unresolvable host warns "the domain does not resolve yet" and continues. No curl to the host, no third-party IP services. The reverse proxy is always asked (no detection). Non-interactive: explicit env answers win; detection runs only with `PAISA_DETECT=1`. Tests stub the resolver through PATH. Documented in `docs/selfhost/README.md`.
