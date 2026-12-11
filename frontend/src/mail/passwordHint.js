// Finds the sentences of a mail that say how to open its protected attachment. Pure: it reads the text the
// page already decrypted and returns strings; nothing is stored, sent or logged.

export const MAX_SENTENCES = 5
export const MAX_LENGTH = 300

export const NO_HINT =
  'This mail does not say. Banks often use your PAN in capitals, or the first 4 letters of your name in capitals followed by your date of birth (DDMM).'

// Words of the rule itself (what the password is made of). Sentences with these come first.
const RULE = /first (?:four|4) letters|date of birth|\bd\.?o\.?b\b|ddmm/i
// Words that only rank a sentence that already talks about a password ("capital gains" alone is no rule).
const WEAK_RULE = /dd\/mm|yyyy|capital/i
// "PAN" counts only in capitals, so "pan-India" and "pan" the cookware are not rules.
const PAN_UPPER = /\bPAN\b(?!-)/
// Words that say a password or protected file is involved at all.
const TOPIC = /pass\s?word|\bpwd\b|पासवर्ड|\bpdf\b|protected|open(?:ing)? the attachment/i
// Security footers ("never share your password"): skipped unless they also carry the rule.
const FOOTER = /\bnever\b|do not share|don't share|\botp\b|fraud/i

const ABBREVIATIONS = new Set(['e.g', 'i.e', 'd.o.b', 'rs', 'mr', 'mrs', 'ms', 'dr', 'no', 'vs', 'etc'])

function isRule(sentence) {
  return RULE.test(sentence) || PAN_UPPER.test(sentence) || (WEAK_RULE.test(sentence) && TOPIC.test(sentence))
}

// Text of an HTML mail (browser only). Scripts and styles are dropped, whitespace inside text is collapsed,
// cells are separated by a space and every block end is a blank line.
export function htmlToText(html) {
  if (!html) return ''
  const doc = new DOMParser().parseFromString(html, 'text/html')
  doc.querySelectorAll('script,style,head').forEach((n) => n.remove())
  const walker = doc.createTreeWalker(doc.body || doc, NodeFilter.SHOW_TEXT)
  for (let n = walker.nextNode(); n; n = walker.nextNode()) n.data = n.data.replace(/\s+/g, ' ')
  doc.querySelectorAll('td,th').forEach((n) => n.append(' '))
  doc.querySelectorAll('br,p,div,li,tr,table,h1,h2,h3,h4,h5,h6').forEach((n) => n.append('\n\n'))
  return doc.body ? doc.body.textContent || '' : ''
}

function endsAbbreviation(before) {
  const token = (before.match(/(\S+)$/) || ['', ''])[1].replace(/^[("'[]+/, '').replace(/\.+$/, '')
  return /^[A-Za-z]$/.test(token) || ABBREVIATIONS.has(token.toLowerCase())
}

// Breaks only on blank lines and on a sentence end (. ! ?) followed by a capital letter or digit; a single
// newline is a space, and "e.g.", "D.O.B.", "Rs." and the like do not end a sentence.
function sentencesOf(text) {
  const out = []
  for (const paragraph of text.split(/\n\s*\n|।\s*/)) {
    const flat = paragraph.replace(/\s+/g, ' ').trim()
    if (!flat) continue
    let start = 0
    const end = /[.!?]+["')\]]*\s+(?=[A-Z0-9])/g
    for (let m = end.exec(flat); m; m = end.exec(flat)) {
      const before = flat.slice(start, m.index + 1)
      if (m[0].startsWith('.') && !m[0].startsWith('..') && endsAbbreviation(before.slice(0, -1))) continue
      out.push(flat.slice(start, m.index + m[0].trimEnd().length).trim())
      start = m.index + m[0].length
    }
    const rest = flat.slice(start).trim()
    if (rest) out.push(rest)
  }
  return out
}

// At most MAX_SENTENCES sentences (each cut to MAX_LENGTH characters) that mention the password rule:
// those that spell out the rule first, then the others, in mail order within each group.
export function passwordHints(text) {
  const rule = []
  const other = []
  const seen = new Set()
  for (const sentence of sentencesOf(text || '')) {
    if (seen.has(sentence)) continue
    const ruled = isRule(sentence)
    if (!ruled && (!TOPIC.test(sentence) || FOOTER.test(sentence))) continue
    seen.add(sentence)
    ;(ruled ? rule : other).push(sentence)
  }
  return [...rule, ...other]
    .slice(0, MAX_SENTENCES)
    .map((s) => (s.length > MAX_LENGTH ? `${s.slice(0, MAX_LENGTH - 1)}…` : s))
}

// The text to search: the plain part when the mail has one, else the HTML part turned into text.
export function hintsForMail(mail) {
  const fromText = passwordHints(mail.text || '')
  // A text part that is only a stub ("view this mail in a browser") says nothing: the HTML part is read then.
  if (fromText.length > 0 || !mail.html) return fromText
  return passwordHints(htmlToText(mail.html))
}
