// Cleans untrusted mail HTML before it goes into the sandboxed iframe.
//
// The iframe already has no scripts and a CSP that blocks remote loads, but a <meta http-equiv=refresh>
// could still navigate the frame to a new document without that CSP, and clicked links would send a
// Referer. So this removes the elements and attributes that can do that. The parse is inert: nothing in
// the message runs or loads while it is being cleaned.

const DROP_TAGS = new Set([
  'META', 'BASE', 'LINK', 'SCRIPT', 'IFRAME', 'FRAME', 'FRAMESET', 'OBJECT', 'EMBED', 'APPLET', 'FORM',
  'SVG', 'MATH', 'TEMPLATE', 'NOSCRIPT',
])
const DROP_ATTRS = new Set(['srcset', 'ping', 'action', 'formaction', 'background', 'poster', 'attributionsrc'])

// http(s), mailto and inline images only. Whitespace and control characters inside a scheme are ignored by
// browsers ("java\tscript:"), so they are stripped before checking. Relative URLs are dropped.
export function isSafeUrl(value) {
  const compact = String(value).replace(/[\u0000- ]/g, '').toLowerCase()
  return /^(https?:|mailto:|data:image\/)/.test(compact)
}

function cleanElement(el) {
  for (const attr of Array.from(el.attributes)) {
    const name = attr.name.toLowerCase()
    const isUrlAttr = name === 'href' || name === 'src' || name.endsWith(':href') || name.endsWith(':src')
    if (name.startsWith('on') || DROP_ATTRS.has(name) || (isUrlAttr && !isSafeUrl(attr.value))) {
      el.removeAttribute(attr.name)
    }
  }
  if (el.tagName === 'A') el.setAttribute('rel', 'noopener noreferrer')
}

function walk(el) {
  for (const child of Array.from(el.children)) {
    if (DROP_TAGS.has(child.tagName.toUpperCase())) {
      child.remove()
      continue
    }
    cleanElement(child)
    walk(child)
  }
}

// doc: a parsed HTML document (or anything with the same head/body/children/attributes shape).
// Returns the head's <style> elements plus the cleaned body markup.
export function sanitizeDocument(doc) {
  const styles = []
  for (const el of Array.from(doc.head?.children ?? [])) {
    if (el.tagName.toUpperCase() === 'STYLE') {
      cleanElement(el)
      styles.push(el.outerHTML)
    }
  }
  walk(doc.body)
  return styles.join('') + doc.body.innerHTML
}

export function sanitizeHtml(html) {
  return sanitizeDocument(new DOMParser().parseFromString(html, 'text/html'))
}
