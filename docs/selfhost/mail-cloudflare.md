# Receive mail with a Cloudflare Email Worker

Choose "cloudflare" in `./setup.sh` when you cannot open port 25 but your domain is on Cloudflare. Cloudflare Email Routing receives the mail and a small Worker posts it to Paisa over HTTPS.

Cloudflare sees your mail in transit. Once it reaches Paisa it is sealed to your key. If that is not acceptable, use [your own receiver](mail-local.md).

Setup writes `MAIL_DOMAIN` and a random `MAIL_INBOUND_TOKEN` to `.env`. Paisa must be reachable over HTTPS at its public URL.

## 1. Email Routing

1. In the Cloudflare dashboard open your domain, then Email, then Email Routing, and enable it (it adds the MX and SPF records).
2. Use the domain you gave as `MAIL_DOMAIN`. To use a subdomain such as `mail.example.com`, add it under Email Routing, Settings, Subdomains.

## 2. Deploy the Worker

The Worker is in `deploy/cloudflare-email-worker/`.

With wrangler:

```
cd deploy/cloudflare-email-worker
cp wrangler.toml.example wrangler.toml     # set PAISA_INBOUND_URL
npx wrangler deploy
grep '^MAIL_INBOUND_TOKEN=' ../../.env | cut -d= -f2- | npx wrangler secret put PAISA_INBOUND_TOKEN
```

The last command reads the token from `.env` without printing it.

Or in the dashboard: Workers & Pages, Create, Hello World, paste `worker.js`, then Settings, Variables:

- `PAISA_INBOUND_URL` = `https://<your-paisa-url>/api/mail/inbound`
- `PAISA_INBOUND_TOKEN` = the `MAIL_INBOUND_TOKEN` value from `.env`, added as a secret
- `MAX_BYTES` (optional) = `26214400`

## 3. Route mail to the Worker

Email Routing, Routing rules, Catch-all address: action "Send to a Worker", pick `paisa-mail`, and enable it. Paisa's addresses are random, so a catch-all is the only rule you need. Paisa answers 404 "Unknown recipient" for addresses nobody has, and the Worker then rejects the mail with "No such user". Any other failure, including a 404 from a wrong URL, makes the Worker fail so Cloudflare retries instead of bouncing real mail.

## 4. Test it

Send a mail to the address shown on the Connect email page. It appears in your Inbox within a few seconds. If it does not, open the Worker's Logs in Cloudflare: a 401 means the token differs from `.env`, a 503 means `MAIL_INBOUND_TOKEN` is not set or mail is off in Paisa, and repeated Worker errors with a 404 mean the URL is wrong.

Remember to apply `.env` changes with `docker compose up -d`.
