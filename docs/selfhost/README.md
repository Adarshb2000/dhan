# Running paisa on your own server

This is the production guide. Follow it top to bottom: it covers what the server needs, the install command, first login, email, upgrades, backups and what to do when something goes wrong. The other pages in this folder are linked where you need them.

## 1. Server requirements

- A Linux server with **Docker Engine** and **Docker Compose v2.17 or later** (`docker compose version`). Your user must be allowed to run `docker` without sudo ([Docker post-install steps](https://docs.docker.com/engine/install/linux-postinstall/)). `curl` (or `wget`), `tar` and `openssl` must be installed. `git` is not needed.
- **RAM:** 2 GB without the local language model, 6 GB with it.
- **Disk:** about 5 GB free when you use the local models (they download about 2.5 GB once), less otherwise.
- **Ports:**
  - 80 and 443 for the bundled Caddy (automatic HTTPS), or whatever port your own reverse proxy uses. Without any proxy paisa listens on 3426.
  - 25 for the built-in mail receiver, only if you choose to receive mail on this server.

## 2. Before you run the installer

Have these ready; the whole install takes about 10 minutes:

- **A domain name**, for example `paisa.example.com`, and access to its DNS settings (for example in Cloudflare).
- **The ports to open** on this server and in your provider's firewall: 80 and 443 for HTTPS, and 25 if Paisa receives your mail on this server.
- **The public IP** of this server (your provider's control panel shows it).
- Optional: an account with an online language-model service (OpenRouter, OpenAI, ...), if you do not run the model on this server.

Every guide is also in the install folder, `docs/selfhost/` (start with `README.md`), and setup tells you which one to read ("Read more") before each question.

## 3. DNS records

Setup prints this list at the end ("Records and settings to create") for your exact answers. Create the records at your DNS provider. In Cloudflare: **DNS > Records > Add record**, choose the type, fill in the name and content, and set the **Proxy status** toggle (orange cloud = proxied, grey cloud = DNS only).

| Type | Name | Content | Proxy | Priority |
| --- | --- | --- | --- | --- |
| A | `paisa.example.com` (the app host) | this server's public IP | orange cloud if you use the Cloudflare proxy, otherwise none | - |
| A | `mail.paisa.example.com` (only with Cloudflare and mail on this server) | this server's public IP | DNS only (grey cloud) | - |
| MX | the mail domain, for example `paisa.example.com` | with Cloudflare: `mail.paisa.example.com`; without: the app host `paisa.example.com` | - | 10 |

Add an AAAA record next to each A record if the server has IPv6.

The Name column shows full host names. Cloudflare accepts the full name. Providers that add your domain themselves want only the part before it (for example `paisa`, `mail.paisa`, or `@` for the domain itself).

- The MX target must be a host name, not an IP address, and it must not be behind the Cloudflare proxy: Cloudflare does not proxy port 25. That is why, with Cloudflare, the MX target is a separate grey-cloud host and the app host stays orange.
- Your own SMTP receiver needs port 25 open. Many home internet providers block it. Test from another machine: `nc -vz mail.paisa.example.com 25`. If it times out, choose the Cloudflare Email Worker for mail instead.
- Cloudflare SSL/TLS mode: **SSL/TLS > Overview**, set **Full** (or **Full (strict)** when the origin has a valid certificate). Never **Flexible**.

Details: [Cloudflare](cloudflare.md), [receive mail on this server](mail-local.md).

## 4. Install

Run this on the server as a normal user (replace the repository name and tag with the ones in your release notes):

```
curl -fsSL https://raw.githubusercontent.com/Adarshb2000/dhan/v1.10.20/install.sh | sh
```

It downloads the release's deploy bundle (a small archive of compose files and scripts) into `~/paisa` (set `PAISA_DIR` to change that) and checks its SHA-256 checksum. Then it runs `setup.sh`, which checks Docker, asks the questions below, writes `.env`, generates all secrets, pulls the prebuilt images and starts everything. The first start downloads the images and can take several minutes. You can also read the script first: download `install.sh`, read it, and run `sh install.sh`.

The questions, in order. Setup explains each one before it asks, names the guide to read ("Read more", with the local path and the web address), and shows numbered choices: type the number or the name. The default is shown like `[5 = none]`; press Enter to take it.

1. **Public URL.** The address people type, such as `https://paisa.example.com`. Use `http://localhost:3426` only to try it on your own machine. If the name does not resolve yet, setup tells you which A record to create.
2. **Reverse proxy.** Who provides HTTPS and sits in front of paisa:
   1. `caddy`: the bundled Caddy gets certificates automatically (needs ports 80 and 443). The easiest choice. [Guide](proxy-caddy-bundled.md).
   2. `host`: your own proxy on this machine ([guide](proxy-host.md)).
   3. `docker`: your own proxy in another container ([guide](proxy-docker.md)).
   4. `custom`: something else; you give its IP addresses.
   5. `none`: no proxy, paisa on port 3426 ([guide](proxy-none.md)).

   For `host` and `docker` setup also asks which proxy software you run (1 nginx, 2 caddy, 3 haproxy, 4 traefik, 5 npm for Nginx Proxy Manager, 6 other) so it can print a ready config block. For `docker` it then asks "How will your proxy container reach Paisa?": 1 through this server's port 3426 (simplest, works for Nginx Proxy Manager; setup prints this server's LAN IP to enter as the forward host), or 2 by joining Paisa's Docker network with a fixed IP (advanced).
3. **Cloudflare.** Whether the site sits behind the Cloudflare proxy (orange cloud). Setup detects it from DNS and suggests an answer. [Cloudflare guide](cloudflare.md).
4. **Local language model.** `yes` runs the models on this server (6 GB RAM, [guide](llm-local.md)); `no` asks for the address, key and model name of a remote OpenAI-compatible service ([guide](llm-remote.md)).
   - **NVIDIA GPU.** Asked only when you chose local models: is an NVIDIA GPU already set up for Docker (driver plus NVIDIA Container Toolkit, so `docker run --rm --gpus all ubuntu nvidia-smi` works)? The default is no, and paisa never detects it for you. `yes` makes the models run on the GPU ([guide](llm-gpu.md)).
5. **Mail.** Paisa gives each user a private address like `k3x9...@<mail domain>`; forward bank and receipt mail there. Using your app domain as the mail domain is fine. 1 `local` receives mail on this server (port 25, DNS records, [guide](mail-local.md)); 2 `cloudflare` uses a Cloudflare Email Worker and needs no open port ([guide](mail-cloudflare.md)); 3 `none` skips it. For `local` setup prints the DNS records to create. You can add mail later by running `./setup.sh` again.
6. **Server email (optional).** Skipped by default. Say `yes` to give an SMTP server (host, port, security, login, sender address); Paisa then emails a link to choose a password and a notice about a sign-in from a new device. See [Server email](#server-email-optional).
7. **Admin password.** Leave blank to get a random one.

For a public URL setup then prints **"Records and settings to create"**: a table of every DNS record (see [section 3](#3-dns-records)), the ports to open, the Cloudflare SSL/TLS mode, and a config block for your proxy software that forwards to the right upstream (`127.0.0.1:3426`, this server's LAN IP and port 3426 for a Docker proxy using the published port, or `paisa-frontend:3000` for a container attached to `paisa-network`). It waits for Enter. You can also do this later.

Once Paisa is running setup tests the public URL (`<your URL>/api/setup-check`) and tells you what is wrong, if anything. After a failure it offers retry, show the instructions again, or skip; the stack keeps running either way. Run the same test any time with:

```
./setup.sh check
```

In non-interactive mode it exits with an error when the check fails. The check is skipped for localhost URLs, and in non-interactive mode unless `PAISA_CHECK_ORIGIN=1`. It also tells you when your proxy does not pass the visitor's address on (`X-Forwarded-For`), which would give all visitors one shared login rate limit.

### Without a terminal

For automation, set `PAISA_NONINTERACTIVE=1` and give the answers as environment variables: `PAISA_URL`, `PAISA_PROXY_MODE`, `PAISA_PROXY_SOFTWARE` (host and docker only), `PAISA_CLOUDFLARE`, `PAISA_LLM` (`local` or `remote`), `PAISA_LLM_GPU` (`nvidia` or `none`, local models only), `PAISA_MAIL` and so on (the names are listed at the top of `setup.sh`):

```
curl -fsSL https://raw.githubusercontent.com/Adarshb2000/dhan/v1.10.20/install.sh | \
  PAISA_NONINTERACTIVE=1 PAISA_URL=https://paisa.example.com PAISA_PROXY_MODE=caddy PAISA_LLM=local PAISA_MAIL=none sh
```

## 5. First login

1. Open your public URL. Sign in as **admin**. The password is printed at the end of the setup output. If you missed it (or left the question blank), read it from the backend log:

   ```
   cd ~/paisa
   docker compose logs backend | grep -A3 "paisa admin"
   ```

   The banner is only in the logs of the first backend container. If the container has since been recreated (an upgrade, or `docker compose up -d` after changing `.env`) and the line is gone, set a new temporary password with the reset command in [section 10](#10-troubleshooting).

2. You are forced to choose a **new username and a new password** before anything else. The username `admin` is not accepted.
3. Create the other users under **More, Manage users**. Give each a temporary password; they must change it at first login. Public sign-up is off. Set `ALLOW_SIGNUP=true` in `.env` and run `docker compose up -d` to open it.

## 6. HTTPS is required for the Inbox

The Inbox opens sealed mail in your browser with the Web Crypto API, which browsers only provide on **HTTPS or on localhost**. Over plain `http://` on a server address the Inbox shows "This browser cannot open sealed mail". Everything else works over HTTP, but use HTTPS for anything beyond a quick try: choose the bundled Caddy or your own proxy.

## 7. Connecting email

Each user gets a private forwarding address under Inbox, Connect email. They set up forwarding in their mail account; mail is sealed to their key on arrival and only their browser can open it. Send users to [forwarding from Gmail or Outlook](mail-forwarding.md). The server side is [mail-local.md](mail-local.md) or [mail-cloudflare.md](mail-cloudflare.md).

Each browser asks once for the user's paisa password to unlock the mail key. If an admin resets a password (or you use the command in section 10), a new key is created and mail received before the reset can no longer be opened.

### Server email (optional)

Separate from receiving your mail: Paisa can also *send* three kinds of message, from an SMTP server you provide. They are off until you set it up, and nothing changes while they are off.

- **Access approved** and **password reset**: an admin can email the person a link to choose their own password, instead of handing over a temporary one. The link works once, for 24 hours. The token is in the part of the address after `#`, so it never reaches a server log. If the email fails the admin sees why and can try again or copy the link.
- **New sign-in**: a notice when someone signs in from a browser the account has not used before (never the first one). It names the time and a short browser and system name, no address.

No message ever contains a password (a mail relay or provider can read what it carries), amounts, accounts or mail text.

Set these in `.env` (`./setup.sh` asks for them; the question is skipped by default) and run `docker compose up -d`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `PUBLIC_URL` | empty | The address people open, such as `https://paisa.example.com`, no trailing slash. Setup writes it from your public URL. Needed for links in email and for passkeys. |
| `SMTP_HOST` | empty | Empty means email is off. |
| `SMTP_PORT` | `587` | |
| `SMTP_USER`, `SMTP_PASSWORD` | empty | Login. An empty user means no login. The password is never logged or shown. |
| `SMTP_FROM` | empty | For example `Paisa <paisa@example.com>`. Required with `SMTP_HOST`. |
| `SMTP_SECURITY` | `starttls` | `none`, `starttls` or `tls`. |
| `SMTP_VERIFY_CERT` | `true` | `false` for a relay on the same machine with a self-signed certificate. |
| `WEBAUTHN_RP_ID` | host of `PUBLIC_URL` | For passkeys: must be the host of `PUBLIC_URL` or a parent domain of it. Passkeys work only from the `PUBLIC_URL` address itself, not from a LAN IP or another host name. |

Email is on when `SMTP_HOST`, `SMTP_FROM` and `PUBLIC_URL` are all set. Test it by creating a user with your own address and choosing "Email a link". Without a terminal, setup reads `PAISA_SMTP=yes`, `PAISA_SMTP_HOST`, `PAISA_SMTP_PORT`, `PAISA_SMTP_SECURITY`, `PAISA_SMTP_USER`, `PAISA_SMTP_PASSWORD`, `PAISA_SMTP_FROM` and `PAISA_SMTP_VERIFY_CERT`.

## 8. Upgrading

In the paisa folder run:

```
./setup.sh
```

It shows your answers and offers `1) keep and restart`, `2) change answers`, `3) update Paisa and restart`. Choose **3**. It asks for the tag to move to (the latest release is the default), downloads and verifies that release's deploy bundle, replaces the compose files and scripts (never `.env` or your data), pulls the new images and restarts. The database is migrated automatically when the backend starts. It never changes your database password or secrets. Back up first ([section 9](#9-backups)).

## 9. Backups

See [backups.md](backups.md): a database dump plus a separate copy of `.env`. Without `SECRETS_KEY` from `.env`, remembered document passwords are lost.

## 10. Troubleshooting

**See what is running.** From the paisa folder:

```
docker compose ps
docker compose logs --tail 100 backend
```

Replace `backend` with `postgres`, `frontend`, `ai-worker`, `caddy`, `llm` or `mail` (services exist only for the options you chose). `docker compose logs -f backend` follows the log live.

**The site does not open or Caddy has no certificate.** The domain must resolve to this server's public IP (`dig +short paisa.example.com`), and ports 80 and 443 must be open in the firewall and your provider's security group. Caddy logs say why a certificate failed: `docker compose logs caddy`.

**What `./setup.sh check` says, and what to do.**

| Message | Fix |
| --- | --- |
| Paisa is not answering locally | The stack is not healthy. Run `docker compose ps` and `docker compose logs --tail 50 backend frontend`. |
| The name ... does not resolve | Create an A (and AAAA) record for the domain pointing to this server's public IP. With the Cloudflare proxy on, Cloudflare addresses are expected. |
| Could not connect | Nothing listens on the port, or a firewall blocks it. Open 80/443 (bundled Caddy), your proxy's port, or 3426 (no proxy). |
| The TLS handshake failed | The certificate is missing or invalid. Bundled Caddy: wait and read `docker compose logs caddy`. Cloudflare: check the SSL/TLS mode. |
| HTTP 502 / 504 / 52x: the proxy cannot reach Paisa | Point the proxy at the upstream setup printed (`127.0.0.1:3426`, or `paisa-frontend:3000`). |
| HTTP ... with an unexpected answer | The domain or the proxy points to another service. |
| Paisa sees the visitor as ..., an address of your proxy | The proxy does not send `X-Forwarded-For`, or `TRUSTED_PROXIES` in `.env` lacks its address. See the proxy guide. |
| ... a Cloudflare address | `TRUSTED_PROXIES_CF` is empty or your proxy drops the header. See [Cloudflare](cloudflare.md). |
| Public URL works. Client IP passes through correctly. | Nothing to do. |

**Port 25 is blocked.** Many home connections and some clouds block inbound port 25. From another network run `nc -vz paisa.example.com 25`; a timeout means blocked. Ask your provider to unblock it, or switch to the Cloudflare Email Worker (`./setup.sh`, change answers, mail = `cloudflare`). See [mail-local.md](mail-local.md).

**Models are still downloading.** After install, `docker compose ps` may show `llm` as starting for several minutes while about 2.5 GB downloads and each model loads once. paisa works meanwhile; SMS, email and receipt parsing start once it is healthy. Watch with `docker compose logs -f llm`.

**The backend keeps restarting.** `docker compose logs backend` shows the reason, usually a failed migration or an unreachable database. Never delete the `postgres` volume to "fix" it: that deletes your data.

**A user forgot their password.** "Forgot password?" on the sign-in page sends a request to the admins. It shows up as a badge on Manage users, where **Reset password** makes a temporary password and opens a ready-to-send mail to the address on the account. A reset permanently locks the mail already stored in that user's Inbox; accounts and transactions stay. Access requests from the public page work the same way. At most 10 requests of each kind wait at a time, and every request is deleted after a week. paisa does not send these mails itself.

**You forgot the admin (or any) password.** Run this in the paisa folder, with the username:

```
docker compose exec backend python -m app.auth.reset_admin <username>
```

It prints a random temporary password once. Sign in with it and choose a new password when asked. All of that user's sessions end. This also creates a **new mail key**, so mail that was already in that user's Inbox can no longer be opened (new mail works). There is no recovery key. If the user is also disabled, enable them under Manage users first.
