# Receive mail on this server

Choose this in `./setup.sh` ("local") to run Paisa's own SMTP receiver. It needs a domain, an open port 25 and an MX record. If you cannot open port 25, use [a Cloudflare Email Worker](mail-cloudflare.md) instead.

Setup adds the `mail` compose profile and writes `MAIL_DOMAIN` and `MAIL_SMTP_PORT` to `.env`.

## DNS

Paisa gives each user a private address like `k3x9...@<mail domain>`. Mail to any address at the mail domain must reach this server, so the mail domain needs an MX record. Using your app domain as the mail domain is fine and is the default.

Setup prints the exact records for your answers, and stores the MX target as `MAIL_MX_HOST` in `.env`. In Cloudflare: **DNS > Records > Add record**.

Without the Cloudflare proxy (app `paisa.example.com`, mail domain `paisa.example.com`):

| Type | Name | Content | Proxy | Priority |
| --- | --- | --- | --- | --- |
| MX | `paisa.example.com` | `paisa.example.com` | - | 10 |

The app's A record already points at this server, so no other record is needed.

With the Cloudflare proxy (orange cloud on the app host):

| Type | Name | Content | Proxy | Priority |
| --- | --- | --- | --- | --- |
| A | `mail.paisa.example.com` | this server's public IP | DNS only (grey cloud) | - |
| MX | `paisa.example.com` | `mail.paisa.example.com` | - | 10 |

The MX target must be a host name with an A or AAAA record. It cannot be an IP address, and it must be **grey cloud (DNS only)**: Cloudflare does not proxy port 25, so a proxied (orange) host would send mail to Cloudflare's servers, which do not accept it. That is why, with Cloudflare, the app host stays orange and a separate grey `mail.` host is the MX target. If `mail.<mail domain>` would be the app host itself, setup uses `smtp.<mail domain>` instead.

The Name column shows full host names. Cloudflare accepts the full name. Providers that add your domain themselves want only the part before it (for example `paisa`, `mail.paisa`, or `@` for the domain itself).

Or use the Cloudflare Email Worker instead ([guide](mail-cloudflare.md)).

## Port 25

Many home ISPs and some cloud providers block inbound port 25. Forward it to this machine on your router and allow it in the firewall. Check from a machine outside your network:

```
nc -vz <MAIL_MX_HOST from .env> 25
```

"succeeded" or "open" means it is reachable. A timeout means it is blocked. Some providers unblock it on request.

If the host port 25 is taken, set another `MAIL_SMTP_PORT`. Senders only use port 25, so you would need to map it yourself.

## TLS certificate (optional)

By default the receiver offers STARTTLS with a self-signed certificate. Mail servers accept that, so you can skip this. To use a real certificate, put the files under `/data` (the mounted volume) and set both in `.env`:

```
MAIL_TLS_CERT=/data/mail/fullchain.pem
MAIL_TLS_KEY=/data/mail/privkey.pem
```

Then run `docker compose up -d` (setup.sh already added `mail` to `COMPOSE_PROFILES` in `.env`). Set both or neither.

## Test it

With `swaks`, using the address from the Connect email page:

```
swaks --to <your-address> --from test@example.com --server paisa.example.com --port 25 \
  --header "Subject: test" --body "Rs.250.00 debited from a/c 1234 to VPA shop@bank"
```

Or with Python:

```
python3 -c "import smtplib; s=smtplib.SMTP('paisa.example.com', 25); s.sendmail('test@example.com', ['<your-address>'], 'Subject: test\n\nhello'); s.quit()"
```

The message appears in your Inbox within a few seconds.

## Privacy

- Mail is sealed to your key the moment it arrives. The server keeps only the sealed copy, and only your browser, unlocked by your password, can read it.
- The server does read each message in memory while it arrives, to find transactions and to pick the right user. It does not keep the readable copy.
- If an admin resets your password, a new key is made and mail sealed to the old key can never be opened again. There is no recovery key.
