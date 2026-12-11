// Fails on any colour literal in src/ outside src/styles/tokens/: hex, rgb(), hsl(), hwb(), lab(), lch(),
// oklab(), oklch(), color(), and CSS named colours (white, red, ...) used as a colour.
// Colours belong in the theme token files; everything else must use var(--token).
//
//   node scripts/check-tokens.mjs
//
// The icon SVG and the PWA manifest are outside src/ and are not scanned. Two files are allowed on purpose:
const ALLOWLIST = new Map([
  // Preset swatches for a tag's colour. Tag colours are user data stored in the database, not theme colours.
  ['src/components/tags/TagForm.jsx', 'tag colour presets are user data'],
  // The sandboxed iframe that shows an email: a separate document that cannot see the page's CSS variables
  // and must render the mail on white, as its sender intended.
  ['src/components/mail/MailMessageView.jsx', 'sandboxed email document'],
])

import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join, relative, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const srcDir = join(root, 'src')
const tokenDir = join(srcDir, 'styles', 'tokens') + sep
const EXT = new Set(['.css', '.js', '.jsx', '.mjs', '.html', '.svg'])
const LITERAL = /#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\(/g

// CSS named colours. transparent, currentColor and inherit are not in the list on purpose: they are not a
// colour choice. A name only counts as a colour where a colour goes: in a colour-ish CSS property, or in a
// colour-ish JS prop (color, fill, stroke, background, stopColor...).
const NAMED = new Set(`aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet brown burlywood
cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan darkgoldenrod darkgray darkgreen darkgrey
darkkhaki darkmagenta darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen darkslateblue darkslategray darkslategrey
darkturquoise darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite forestgreen fuchsia gainsboro ghostwhite
gold goldenrod gray green greenyellow grey honeydew hotpink indianred indigo ivory khaki lavender lavenderblush lawngreen lemonchiffon
lightblue lightcoral lightcyan lightgoldenrodyellow lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue
lightslategray lightslategrey lightsteelblue lightyellow lime limegreen linen magenta maroon mediumaquamarine mediumblue mediumorchid
mediumpurple mediumseagreen mediumslateblue mediumspringgreen mediumturquoise mediumvioletred midnightblue mintcream mistyrose moccasin
navajowhite navy oldlace olive olivedrab orange orangered orchid palegoldenrod palegreen paleturquoise palevioletred papayawhip peachpuff
peru pink plum powderblue purple rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown seagreen seashell sienna silver
skyblue slateblue slategray slategrey snow springgreen steelblue tan teal thistle tomato turquoise violet wheat white whitesmoke yellow
yellowgreen`.split(/\s+/))
const CSS_COLOR_PROP = /^(?:color|background(?:-color|-image)?|border(?:-[a-z]+)*|outline(?:-color)?|fill|stroke|box-shadow|text-shadow|stop-color|accent-color|caret-color|column-rule(?:-color)?|text-decoration(?:-color)?|-webkit-text-fill-color|-webkit-tap-highlight-color)$/
const JS_COLOR_PROP = /\b(?:color|backgroundColor|background|borderColor|fill|stroke|stopColor|outlineColor)\s*[:=]\s*\{?\s*['"]([a-zA-Z]+)['"]/g

function namedColours(rel, line) {
  const found = []
  if (rel.endsWith('.css')) {
    for (const m of line.matchAll(/([a-z-]+)\s*:\s*([^;{}]*)/g)) {
      if (!CSS_COLOR_PROP.test(m[1])) continue
      // drop var(...) and url(...) so a token or file name is not read as a colour
      const value = m[2].replace(/var\([^)]*\)|url\([^)]*\)/g, ' ')
      for (const w of value.match(/[a-zA-Z]+/g) || []) if (NAMED.has(w.toLowerCase())) found.push(w)
    }
  } else {
    for (const m of line.matchAll(JS_COLOR_PROP)) if (NAMED.has(m[1].toLowerCase())) found.push(m[1])
  }
  return found
}

function* walk(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name === 'assets') continue // fonts and other binaries
      yield* walk(full)
    } else if (EXT.has(entry.name.slice(entry.name.lastIndexOf('.')))) {
      yield full
    }
  }
}

const problems = []
const defined = new Set()
const used = []
let scanned = 0
for (const file of walk(srcDir)) {
  const text = readFileSync(file, 'utf8')
  for (const m of text.matchAll(/(--[a-z0-9-]+)\s*:/g)) defined.add(m[1])
  for (const m of text.matchAll(/var\((--[a-z0-9-]+)/g)) used.push([relative(root, file).split(sep).join('/'), m[1]])
  if (file.startsWith(tokenDir)) continue
  const rel = relative(root, file).split(sep).join('/')
  if (ALLOWLIST.has(rel)) continue
  scanned++
  readFileSync(file, 'utf8')
    .split('\n')
    .forEach((line, i) => {
      for (const m of line.matchAll(LITERAL)) problems.push(`${rel}:${i + 1}: ${m[0]}  ${line.trim().slice(0, 90)}`)
      for (const w of namedColours(rel, line)) problems.push(`${rel}:${i + 1}: named colour "${w}"  ${line.trim().slice(0, 90)}`)
    })
}

// A var(--name) that no stylesheet defines is a token that was renamed or removed: it renders as nothing.
for (const [file, name] of used) {
  if (!defined.has(name)) problems.push(`${file}: var(${name}) is not defined by any token or stylesheet`)
}

if (problems.length) {
  console.error(`check-tokens: ${problems.length} colour literal(s) outside src/styles/tokens/, or undefined token reference(s):`)
  for (const p of problems) console.error(`  ${p}`)
  process.exit(1)
}
console.log(`check-tokens: ok (${scanned} files scanned, ${ALLOWLIST.size} allowlisted)`)
