// A small MIME parser for reading forwarded mail in the browser. No dependencies.
//
// Covers multipart (nested), base64 and quoted-printable bodies, charsets through TextDecoder,
// and RFC 2047 encoded-word headers. It is for display only and never executes anything.

const MAX_DEPTH = 8

function bytesToBinary(bytes) {
  let out = ''
  for (let i = 0; i < bytes.length; i += 0x8000) out += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
  return out
}

function binaryToBytes(text) {
  const out = new Uint8Array(text.length)
  for (let i = 0; i < text.length; i++) out[i] = text.charCodeAt(i) & 0xff
  return out
}

function decodeCharset(bytes, charset) {
  const label = (charset || 'utf-8').trim().toLowerCase().replace(/^"|"$/g, '')
  try {
    return new TextDecoder(label).decode(bytes)
  } catch {
    return new TextDecoder('utf-8').decode(bytes)
  }
}

function decodeBase64(text) {
  const clean = text.replace(/[^A-Za-z0-9+/]/g, '')
  const padded = clean + '='.repeat((4 - (clean.length % 4)) % 4)
  try {
    return binaryToBytes(atob(padded))
  } catch {
    return new Uint8Array(0)
  }
}

function decodeQuotedPrintable(text, forHeader = false) {
  let src = forHeader ? text.replace(/_/g, ' ') : text.replace(/=\r?\n/g, '')
  const out = []
  for (let i = 0; i < src.length; i++) {
    const ch = src[i]
    if (ch === '=' && /^[0-9A-Fa-f]{2}$/.test(src.slice(i + 1, i + 3))) {
      out.push(parseInt(src.slice(i + 1, i + 3), 16))
      i += 2
    } else {
      out.push(src.charCodeAt(i) & 0xff)
    }
  }
  return new Uint8Array(out)
}

// Decode RFC 2047 encoded words in a header value (given as a binary string).
export function decodeHeaderValue(value) {
  const words = /=\?([^?\s]+)\?([BbQq])\?([^?\s]*)\?=/g
  // Whitespace between two encoded words is dropped.
  const joined = value.replace(/(\?=)\s+(?==\?[^?\s]+\?[BbQq]\?)/g, '$1')
  if (!words.test(joined)) return decodeCharset(binaryToBytes(value), 'utf-8').trim()
  words.lastIndex = 0
  let result = ''
  let last = 0
  let match
  while ((match = words.exec(joined)) !== null) {
    result += decodeCharset(binaryToBytes(joined.slice(last, match.index)), 'utf-8')
    const data =
      match[2].toLowerCase() === 'b' ? decodeBase64(match[3]) : decodeQuotedPrintable(match[3], true)
    result += decodeCharset(data, match[1].split('*')[0])
    last = words.lastIndex
  }
  result += decodeCharset(binaryToBytes(joined.slice(last)), 'utf-8')
  return result.trim()
}

function splitHead(text) {
  const match = /\r?\n\r?\n/.exec(text)
  if (!match) return [text, '']
  return [text.slice(0, match.index), text.slice(match.index + match[0].length)]
}

function parseHeaders(head) {
  const headers = {}
  const lines = head.replace(/\r?\n[ \t]+/g, ' ').split(/\r?\n/)
  for (const line of lines) {
    const colon = line.indexOf(':')
    if (colon <= 0) continue
    const name = line.slice(0, colon).trim().toLowerCase()
    if (!(name in headers)) headers[name] = line.slice(colon + 1).trim()
  }
  return headers
}

// "text/plain; charset=utf-8; name*=utf-8''a%20b" -> { type, params }
export function parseParameterized(value = '') {
  const parts = []
  let current = ''
  let quoted = false
  for (const ch of value) {
    if (ch === '"') quoted = !quoted
    if (ch === ';' && !quoted) {
      parts.push(current)
      current = ''
    } else {
      current += ch
    }
  }
  parts.push(current)
  const params = {}
  const extended = {}
  for (const part of parts.slice(1)) {
    const eq = part.indexOf('=')
    if (eq <= 0) continue
    let name = part.slice(0, eq).trim().toLowerCase()
    let val = part.slice(eq + 1).trim()
    if (val.startsWith('"') && val.endsWith('"') && val.length >= 2) val = val.slice(1, -1).replace(/\\(.)/g, '$1')
    if (name.endsWith('*')) {
      // RFC 2231: charset'lang'percent-encoded
      name = name.slice(0, -1)
      const m = /^([^']*)'[^']*'(.*)$/.exec(val)
      if (m) {
        const bytes = binaryToBytes(m[2].replace(/%([0-9A-Fa-f]{2})/g, (_, h) => String.fromCharCode(parseInt(h, 16))))
        extended[name] = decodeCharset(bytes, m[1] || 'utf-8')
        continue
      }
    }
    params[name] = decodeHeaderValue(val)
  }
  return { type: parts[0].trim().toLowerCase(), params: { ...params, ...extended } }
}

function decodeBody(body, encoding) {
  const how = (encoding || '7bit').trim().toLowerCase()
  if (how === 'base64') return decodeBase64(body)
  if (how === 'quoted-printable') return decodeQuotedPrintable(body)
  return binaryToBytes(body)
}

function splitMultipart(body, boundary) {
  const parts = []
  const marker = `--${boundary}`
  const lines = body.split(/\r?\n/)
  let current = null
  for (const line of lines) {
    if (line.startsWith(marker)) {
      if (current !== null) parts.push(current.join('\n'))
      if (line.startsWith(`${marker}--`)) {
        current = null
        break
      }
      current = []
    } else if (current !== null) {
      current.push(line)
    }
  }
  if (current !== null) parts.push(current.join('\n'))
  return parts
}

function walk(entity, out, depth) {
  const [head, body] = splitHead(entity)
  const headers = parseHeaders(head)
  const ctype = parseParameterized(headers['content-type'] || 'text/plain; charset=us-ascii')
  const disposition = parseParameterized(headers['content-disposition'] || '')

  if (ctype.type.startsWith('multipart/') && ctype.params.boundary && depth < MAX_DEPTH) {
    for (const part of splitMultipart(body, ctype.params.boundary)) walk(part, out, depth + 1)
    return
  }
  if (ctype.type === 'message/rfc822' && depth < MAX_DEPTH && disposition.type !== 'attachment') {
    walk(body, out, depth + 1)
    return
  }

  const data = decodeBody(body, headers['content-transfer-encoding'])
  const filename = disposition.params.filename || ctype.params.name || ''
  const isText = ctype.type === 'text/plain' || ctype.type === 'text/html'
  if (isText && disposition.type !== 'attachment' && !filename) {
    const text = decodeCharset(data, ctype.params.charset)
    if (ctype.type === 'text/html') out.html.push(text)
    else out.text.push(text)
    return
  }
  if (filename || disposition.type === 'attachment') {
    out.attachments.push({
      name: filename || 'attachment',
      contentType: ctype.type,
      size: data.length,
      bytes: data,
    })
  }
}

// bytes: Uint8Array of a whole RFC 822 message.
// Returns { headers: { from, to, subject, date }, text, html, attachments: [{ name, contentType, size, bytes }] }.
export function parseMime(bytes) {
  const source = bytesToBinary(bytes)
  const [head] = splitHead(source)
  const raw = parseHeaders(head)
  const headers = {
    from: decodeHeaderValue(raw.from || ''),
    to: decodeHeaderValue(raw.to || ''),
    subject: decodeHeaderValue(raw.subject || ''),
    date: raw.date || '',
  }
  const out = { text: [], html: [], attachments: [] }
  walk(source, out, 0)
  return {
    headers,
    text: out.text.join('\n\n').trim(),
    html: out.html.join('\n').trim(),
    attachments: out.attachments,
  }
}
