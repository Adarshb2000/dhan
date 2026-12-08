// Cloudflare Email Worker: forwards each received message to Paisa.
// Setup and testing: docs/selfhost/mail-cloudflare.md
//
// Variables (Worker settings):
//   PAISA_INBOUND_URL     e.g. https://paisa.example.com/api/mail/inbound
//   PAISA_INBOUND_TOKEN   secret, the MAIL_INBOUND_TOKEN value from Paisa's .env
//   MAX_BYTES             optional, largest message to forward (default 26214400)

const DEFAULT_MAX_BYTES = 26214400

// Paisa answers 404 with this detail only when no user has the address. Any other 404 is a
// misconfiguration, so the Worker fails and Cloudflare retries instead of bouncing real mail.
const UNKNOWN_RECIPIENT = 'Unknown recipient'

async function isUnknownRecipient(response) {
  try {
    return (await response.json()).detail === UNKNOWN_RECIPIENT
  } catch {
    return false
  }
}

export default {
  async email(message, env, ctx) {
    const parsed = Number.parseInt(env.MAX_BYTES, 10)
    const maxBytes = Number.isFinite(parsed) && parsed > 0 ? parsed : DEFAULT_MAX_BYTES

    if (message.rawSize > maxBytes) {
      message.setReject('Message too large')
      return
    }

    // Read the raw message, stopping early if it turns out larger than the limit.
    const chunks = []
    let size = 0
    const reader = message.raw.getReader()
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      size += value.byteLength
      if (size > maxBytes) {
        await reader.cancel()
        message.setReject('Message too large')
        return
      }
      chunks.push(value)
    }
    const body = new Uint8Array(size)
    let at = 0
    for (const chunk of chunks) {
      body.set(chunk, at)
      at += chunk.byteLength
    }

    const url = new URL(env.PAISA_INBOUND_URL)
    url.searchParams.set('rcpt', message.to)
    const response = await fetch(url.toString(), {
      method: 'POST',
      headers: {
        'X-Paisa-Inbound-Token': env.PAISA_INBOUND_TOKEN,
        'Content-Type': 'message/rfc822',
      },
      body,
    })

    if (response.ok) return
    if (response.status === 404 && (await isUnknownRecipient(response))) {
      message.setReject('No such user')
      return
    }
    if (response.status === 413) {
      message.setReject('Message too large')
      return
    }
    // Anything else, including any other 404 such as a wrong URL (auth problem, server down): fail so Cloudflare retries or bounces the message.
    throw new Error(`Paisa answered ${response.status}`)
  },
}
