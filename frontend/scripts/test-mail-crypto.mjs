// Checks the browser mail crypto against the backend's fixture vector, and the MIME parser.
// Run: node frontend/scripts/test-mail-crypto.mjs  (Node 22, no dependencies)
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { gzipSync } from 'node:zlib'
import { b64decode, gunzip, openSealed, PasskeyUnwrapError, passkeyKek, unwrapFromPasskey, unwrapPrivateKey, wrapForPasskey, WrongKeyPassword } from '../src/crypto/mailCrypto.js'
import { parseMime } from '../src/mail/mime.js'
import { safeGmailLink } from '../src/mail/gmailLink.js'
import { isSafeUrl, sanitizeDocument } from '../src/mail/sanitizeHtml.js'
import worker from '../../deploy/cloudflare-email-worker/worker.js'

const vectorPath = fileURLToPath(new URL('../../backend/tests/fixtures/mail_crypto_vector.json', import.meta.url))
const v = JSON.parse(readFileSync(vectorPath, 'utf8'))
const bundle = { key_id: v.key_id, wrapped: v.wrapped, salt: v.salt, iterations: v.iterations }
const pub = b64decode(v.public_key)
let passed = 0

async function test(name, fn) {
  try {
    await fn()
    passed++
  } catch (err) {
    console.error(`FAIL ${name}: ${err.message}`)
    process.exitCode = 1
  }
}

const key = await unwrapPrivateKey(bundle, v.password)

await test('private key is non-extractable', async () => {
  assert.equal(key.extractable, false)
  await assert.rejects(() => globalThis.crypto.subtle.exportKey('pkcs8', key))
})
await test('meta opens to the vector plaintext', async () => {
  const out = await openSealed(key, pub, v.message_id, 'meta', b64decode(v.meta_sealed))
  assert.deepEqual(out, b64decode(v.meta_plaintext))
})
await test('raw opens to the vector plaintext', async () => {
  const out = await openSealed(key, pub, v.message_id, 'raw', b64decode(v.raw_sealed))
  assert.deepEqual(out, b64decode(v.raw_plaintext))
})
await test('wrong password throws WrongKeyPassword', async () => {
  await assert.rejects(() => unwrapPrivateKey(bundle, 'not the password'), WrongKeyPassword)
})
await test('passkey wrap: opens, non-extractable, reads the vector mail', async () => {
  const prf = globalThis.crypto.getRandomValues(new Uint8Array(32))
  const salt = Buffer.from(globalThis.crypto.getRandomValues(new Uint8Array(32))).toString('base64')
  const kek = await passkeyKek(prf, salt)
  assert.equal(kek.extractable, false)
  const wrapped = await wrapForPasskey(kek, bundle, v.password)
  const opened = await unwrapFromPasskey(kek, v.key_id, wrapped)
  assert.equal(opened.extractable, false)
  const out = await openSealed(opened, pub, v.message_id, 'meta', b64decode(v.meta_sealed))
  assert.deepEqual(out, b64decode(v.meta_plaintext))
})
await test('passkey wrap: another PRF output, salt or key id does not open it', async () => {
  const prf = globalThis.crypto.getRandomValues(new Uint8Array(32))
  const salt = Buffer.from(new Uint8Array(32).fill(7)).toString('base64')
  const wrapped = await wrapForPasskey(await passkeyKek(prf, salt), bundle, v.password)
  const other = globalThis.crypto.getRandomValues(new Uint8Array(32))
  await assert.rejects(() => (async () => unwrapFromPasskey(await passkeyKek(other, salt), v.key_id, wrapped))(), PasskeyUnwrapError)
  await assert.rejects(
    async () => unwrapFromPasskey(await passkeyKek(prf, Buffer.from(new Uint8Array(32).fill(8)).toString('base64')), v.key_id, wrapped),
    PasskeyUnwrapError,
  )
  await assert.rejects(
    async () => unwrapFromPasskey(await passkeyKek(prf, salt), '00000000-0000-4000-8000-000000000000', wrapped),
    PasskeyUnwrapError,
  )
  await assert.rejects(() => wrapForPasskey(null, bundle, 'wrong password'), WrongKeyPassword)
})
await test('wrong message id fails', async () => {
  const other = '00000000-0000-4000-8000-000000000000'
  await assert.rejects(() => openSealed(key, pub, other, 'meta', b64decode(v.meta_sealed)))
})
await test('wrong part name fails', async () => {
  await assert.rejects(() => openSealed(key, pub, v.message_id, 'raw', b64decode(v.meta_sealed)))
})
await test('gunzip round trip', async () => {
  const out = await gunzip(new Uint8Array(gzipSync(Buffer.from('hello mail'))))
  assert.equal(new TextDecoder().decode(out), 'hello mail')
})

const enc = (s) => new TextEncoder().encode(s)

await test('mime: plain text with encoded-word subject', () => {
  const msg = parseMime(
    enc(
      'From: =?UTF-8?B?QWxlcnRzIOKCuQ==?= <alerts@bank.example>\r\nTo: me@x.test\r\n' +
        'Subject: =?UTF-8?Q?Debit_of_=E2=82=B9250?=\r\nDate: Mon, 1 Dec 2025 10:00:00 +0530\r\n' +
        'Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n' +
        'Rs. 250 debited =E2=80=94 soft=\r\nbreak\r\n',
    ),
  )
  assert.equal(msg.headers.subject, 'Debit of ₹250')
  assert.equal(msg.headers.from, 'Alerts ₹ <alerts@bank.example>')
  assert.equal(msg.text, 'Rs. 250 debited — softbreak')
  assert.equal(msg.html, '')
  assert.equal(msg.attachments.length, 0)
})

await test('mime: multipart/alternative with html', () => {
  const msg = parseMime(
    enc(
      'Subject: Hi\r\nContent-Type: multipart/alternative; boundary="b1"\r\n\r\n--b1\r\n' +
        'Content-Type: text/plain; charset=iso-8859-1\r\nContent-Transfer-Encoding: base64\r\n\r\n' +
        `${Buffer.from([0x63, 0x61, 0x66, 0xe9]).toString('base64')}\r\n--b1\r\n` +
        'Content-Type: text/html; charset=utf-8\r\n\r\n<p>caf&eacute;</p>\r\n--b1--\r\n',
    ),
  )
  assert.equal(msg.text, 'café')
  assert.equal(msg.html, '<p>caf&eacute;</p>')
})

await test('mime: pdf attachment', () => {
  const pdf = Buffer.from('%PDF-1.4 fake')
  const msg = parseMime(
    enc(
      'Subject: Statement\r\nContent-Type: multipart/mixed; boundary=outer\r\n\r\n--outer\r\n' +
        'Content-Type: text/plain\r\n\r\nSee attached.\r\n--outer\r\n' +
        'Content-Type: application/pdf; name="stmt.pdf"\r\nContent-Disposition: attachment; filename="stmt.pdf"\r\n' +
        `Content-Transfer-Encoding: base64\r\n\r\n${pdf.toString('base64')}\r\n--outer--\r\n`,
    ),
  )
  assert.equal(msg.text, 'See attached.')
  assert.equal(msg.attachments.length, 1)
  assert.equal(msg.attachments[0].name, 'stmt.pdf')
  assert.equal(msg.attachments[0].contentType, 'application/pdf')
  assert.equal(msg.attachments[0].size, pdf.length)
  assert.equal(Buffer.from(msg.attachments[0].bytes).toString(), '%PDF-1.4 fake')
})

// HTML sanitizer. Node has no DOMParser, so these tests build a small element tree with the same
// shape the sanitizer uses (tagName, attributes, children, remove, outerHTML/innerHTML).
function el(tagName, attrs = {}, children = []) {
  const node = {
    tagName,
    attributes: Object.entries(attrs).map(([name, value]) => ({ name, value })),
    children,
    removeAttribute(name) {
      node.attributes = node.attributes.filter((a) => a.name !== name)
    },
    setAttribute(name, value) {
      node.removeAttribute(name)
      node.attributes.push({ name, value })
    },
    remove() {
      node.parent.children = node.parent.children.filter((c) => c !== node)
    },
    get outerHTML() {
      const attrText = node.attributes.map((a) => ` ${a.name}="${a.value}"`).join('')
      return `<${tagName.toLowerCase()}${attrText}>${node.innerHTML}</${tagName.toLowerCase()}>`
    },
    get innerHTML() {
      return node.children.map((c) => c.outerHTML).join('')
    },
  }
  for (const c of children) c.parent = node
  return node
}

await test('sanitizer drops refresh meta, base, script, handlers and unsafe URLs', () => {
  const body = el('BODY', {}, [
    el('META', { 'http-equiv': 'refresh', content: '0;url=https://tracker.example/' }),
    el('BASE', { href: 'https://tracker.example/' }),
    el('SCRIPT', {}, []),
    el('FORM', { action: 'https://x.example' }, [el('INPUT')]),
    el('P', { onclick: 'steal()', style: 'color:red' }, [
      el('A', { href: 'javascript:alert(1)' }),
      el('A', { href: ' JaVa\tScRiPt:alert(1)' }),
      el('A', { href: 'https://bank.example/x', target: '_blank' }),
      el('IMG', { src: 'data:image/png;base64,AAAA' }),
      el('IMG', { src: 'cid:logo' }),
    ]),
  ])
  const head = el('HEAD', {}, [el('STYLE', {}, []), el('META', { 'http-equiv': 'refresh' })])
  const html = sanitizeDocument({ head, body })
  for (const bad of ['<meta', '<base', '<script', '<form', 'onclick', 'javascript', 'JaVa', 'tracker', 'cid:', 'refresh']) {
    assert.ok(!html.includes(bad), `still contains ${bad}: ${html}`)
  }
  assert.ok(html.includes('<style>'))
  assert.ok(html.includes('style="color:red"'))
  assert.ok(html.includes('href="https://bank.example/x"'))
  assert.ok(html.includes('rel="noopener noreferrer"'))
  assert.ok(html.includes('data:image/png;base64,AAAA'))
})
await test('isSafeUrl allows only http(s), mailto and data images', () => {
  assert.equal(isSafeUrl('https://a.example'), true)
  assert.equal(isSafeUrl('mailto:a@b.example'), true)
  assert.equal(isSafeUrl('data:image/png;base64,AA'), true)
  assert.equal(isSafeUrl('data:text/html,<p>'), false)
  assert.equal(isSafeUrl('javascript:alert(1)'), false)
  assert.equal(isSafeUrl('/relative'), false)
})

await test('gmail link: only Gmail verification links are shown', () => {
  const ok = 'https://mail.google.com/mail/vf-%5BANGjdJ%5D-abc'
  assert.equal(safeGmailLink(ok), ok)
  assert.equal(safeGmailLink('https://mail.google.com/mail/u/0/vf-abc123'), 'https://mail.google.com/mail/u/0/vf-abc123')
  assert.equal(safeGmailLink('https://mail-settings.google.com/mail/vf-abc'), 'https://mail-settings.google.com/mail/vf-abc')
  assert.equal(safeGmailLink('javascript:alert(1)'), null)
  assert.equal(safeGmailLink('https://evil.example/?u=https://mail.google.com/mail/vf-abc'), null)
  assert.equal(safeGmailLink('https://mail.google.com.evil.example/mail/vf-abc'), null)
  assert.equal(safeGmailLink('https://www.google.com/url?q=https://mail.google.com/mail/vf-abc'), null)
  assert.equal(safeGmailLink(null), null)
})

// Cloudflare Worker: how it answers each Paisa status.
function fakeMessage(bytes, rawSize = bytes.length) {
  const calls = { rejected: null }
  return {
    calls,
    to: 'abc@mail.example.com',
    rawSize,
    raw: new Blob([bytes]).stream(),
    setReject(reason) {
      calls.rejected = reason
    },
  }
}

async function runWorker(status, bytes = enc('Subject: x\r\n\r\nhi'), env = {}, rawSize, body = '{}') {
  const seen = {}
  const realFetch = globalThis.fetch
  globalThis.fetch = async (url, init) => {
    Object.assign(seen, { url, init })
    return new Response(body, { status })
  }
  const message = fakeMessage(bytes, rawSize)
  try {
    await worker.email(message, { PAISA_INBOUND_URL: 'https://p.example.com/api/mail/inbound', PAISA_INBOUND_TOKEN: 'tok', ...env }, {})
  } finally {
    globalThis.fetch = realFetch
  }
  return { seen, message }
}

await test('worker: posts raw mail with token and rcpt, accepts on 2xx', async () => {
  const { seen, message } = await runWorker(202)
  assert.equal(new URL(seen.url).searchParams.get('rcpt'), 'abc@mail.example.com')
  assert.equal(seen.init.headers['X-Paisa-Inbound-Token'], 'tok')
  assert.equal(seen.init.headers['Content-Type'], 'message/rfc822')
  assert.equal(new TextDecoder().decode(seen.init.body), 'Subject: x\r\n\r\nhi')
  assert.equal(message.calls.rejected, null)
})
await test('worker: 404 rejects, 413 rejects, 500 throws', async () => {
  const unknown = JSON.stringify({ detail: 'Unknown recipient' })
  assert.equal((await runWorker(404, undefined, {}, undefined, unknown)).message.calls.rejected, 'No such user')
  assert.equal((await runWorker(413)).message.calls.rejected, 'Message too large')
  await assert.rejects(() => runWorker(500))
})
await test('worker: a 404 that is not "Unknown recipient" throws so mail is retried', async () => {
  await assert.rejects(() => runWorker(404, undefined, {}, undefined, JSON.stringify({ detail: 'Not Found' })))
  await assert.rejects(() => runWorker(404, undefined, {}, undefined, '<html>nope</html>'))
})
await test('worker: oversize message is rejected without calling Paisa', async () => {
  const { seen, message } = await runWorker(202, enc('0123456789'), { MAX_BYTES: '5' })
  assert.equal(message.calls.rejected, 'Message too large')
  assert.equal(seen.url, undefined)
})

if (process.exitCode) {
  console.error('mail crypto tests FAILED')
} else {
  console.log(`mail crypto tests: ${passed} passed`)
}
