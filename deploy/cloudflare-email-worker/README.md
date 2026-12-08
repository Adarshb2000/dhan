# Paisa Cloudflare Email Worker

A small Worker that receives mail from Cloudflare Email Routing and posts it to your Paisa server. It has no dependencies.

Full setup, deploy and test steps: [docs/selfhost/mail-cloudflare.md](../../docs/selfhost/mail-cloudflare.md).

Files:

- `worker.js`: the Worker.
- `wrangler.toml.example`: copy to `wrangler.toml` and edit `PAISA_INBOUND_URL`.
