// Contrast check for every theme and mode, computed from the token files (no browser needed).
//
//   node scripts/check-contrast.mjs            prints the table, exits 1 if any pair is below its threshold
//   node scripts/check-contrast.mjs --verbose  also prints every pair, not only the worst per group
//
// Thresholds follow WCAG 2.2: 4.5:1 for text and amounts on the surface they sit on, 3:1 for chart marks
// and the focus ring (graphics and large text). A translucent surface (Classic glass) is composited over
// --surface-0 first; translucent soft backgrounds are composited over --surface-1.
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const tokenDir = join(here, '..', 'src', 'styles', 'tokens')
const verbose = process.argv.includes('--verbose')

// Every theme and mode must define all of these.
export const REQUIRED = [
  'surface-0', 'surface-1', 'surface-2', 'surface-3', 'surface-blur', 'surface-backdrop',
  'text-1', 'text-2', 'text-3',
  'accent', 'accent-contrast', 'accent-soft', 'accent-fill', 'accent-text-fill', 'border-input',
  'positive', 'negative', 'warning', 'info',
  'positive-soft', 'negative-soft', 'warning-soft', 'info-soft',
  'negative-contrast', 'warning-contrast',
  'border-1', 'border-2',
  'radius-sm', 'radius-md', 'radius-lg', 'radius-pill',
  'shadow-1', 'shadow-2', 'shadow-3', 'shadow-accent',
  'font-body', 'font-display', 'font-num',
  'fs-xs', 'fs-sm', 'fs-base', 'fs-lg', 'fs-xl', 'fs-2xl', 'fs-3xl',
  'fw-regular', 'fw-medium', 'fw-bold', 'tracking-display',
  'ease', 'dur-fast', 'dur-base',
  'chart-1', 'chart-2', 'chart-3', 'chart-4', 'chart-5', 'chart-6', 'chart-7', 'chart-8', 'chart-other', 'chart-grid',
  'focus-ring', 'scrim', 'scrim-soft', 'scrim-strong', 'auth-backdrop',
]

// ---------- parsing ----------

function parseColor(str) {
  const s = str.trim().toLowerCase()
  let m = s.match(/^#([0-9a-f]{3,8})$/)
  if (m) {
    let h = m[1]
    if (h.length === 3 || h.length === 4) h = [...h].map((c) => c + c).join('')
    if (h.length !== 6 && h.length !== 8) throw new Error(`bad hex ${str}`)
    const n = (i) => parseInt(h.slice(i, i + 2), 16)
    return { r: n(0), g: n(2), b: n(4), a: h.length === 8 ? n(6) / 255 : 1 }
  }
  m = s.match(/^rgba?\(\s*([\d.]+)[\s,]+([\d.]+)[\s,]+([\d.]+)(?:[\s,/]+([\d.]+%?))?\s*\)$/)
  if (m) {
    let a = 1
    if (m[4] !== undefined) a = m[4].endsWith('%') ? parseFloat(m[4]) / 100 : parseFloat(m[4])
    return { r: +m[1], g: +m[2], b: +m[3], a }
  }
  throw new Error(`cannot parse colour: ${str}`)
}

// Every colour literal inside a value such as a gradient.
function colorsIn(value) {
  const found = value.match(/#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)/g) || []
  return found.map(parseColor)
}

function over(top, bottom) {
  const a = top.a
  return {
    r: top.r * a + bottom.r * (1 - a),
    g: top.g * a + bottom.g * (1 - a),
    b: top.b * a + bottom.b * (1 - a),
    a: 1,
  }
}

function luminance({ r, g, b }) {
  const f = (v) => {
    v /= 255
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4
  }
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
}

function ratio(fg, bg) {
  const l1 = luminance(fg)
  const l2 = luminance(bg)
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05)
}

function loadThemes() {
  const themes = {}
  for (const file of readdirSync(tokenDir).sort()) {
    if (!file.endsWith('.css') || file === 'base.css') continue
    const css = readFileSync(join(tokenDir, file), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
    const blocks = [...css.matchAll(/:root\[data-theme-name='([a-z]+)'\](?:\[data-mode='([a-z]+)'\])?\s*\{([^}]*)\}/g)]
    for (const [, name, mode, body] of blocks) {
      const vars = {}
      for (const d of body.matchAll(/--([a-z0-9-]+)\s*:\s*([^;]+);/g)) vars[d[1]] = d[2].trim()
      const t = (themes[name] ||= { base: {}, light: null, dark: null })
      if (mode) t[mode] = { ...(t[mode] || {}), ...vars }
      else Object.assign(t.base, vars)
    }
  }
  return themes
}

// ---------- checks ----------

const TEXT_MIN = 4.5
const GRAPHIC_MIN = 3

function checkMode(themeName, mode, vars) {
  const missing = REQUIRED.filter((k) => !(k in vars))
  const rows = []
  const fails = []
  if (missing.length) {
    fails.push(`${themeName}/${mode}: missing tokens: ${missing.join(', ')}`)
    return { rows, fails }
  }
  const resolve = (v) => v.replace(/var\(--([a-z0-9-]+)\)/g, (_, k) => resolve(vars[k] ?? ''))
  const col = (k) => parseColor(resolve(vars[k]))
  const s0 = col('surface-0')
  if (s0.a !== 1 || col('surface-2').a !== 1) fails.push(`${themeName}/${mode}: surface-0 and surface-2 must be opaque`)
  const surf = [0, 1, 2, 3].map((i) => over(col(`surface-${i}`), s0))
  const s1 = surf[1]

  const group = (label, min, pairs) => {
    // pairs: [name, fg, bg, bgLabel]
    let worst = { r: Infinity }
    for (const [name, fg, bg, bgName] of pairs) {
      const r = ratio(over(fg, bg), bg)
      if (verbose) console.log(`    ${themeName}/${mode} ${label}: ${name} on ${bgName} = ${r.toFixed(2)}`)
      if (r < worst.r) worst = { r, name: `${name} on ${bgName}` }
      if (r < min) fails.push(`${themeName}/${mode}: ${name} on ${bgName} = ${r.toFixed(2)} (< ${min})`)
    }
    rows.push({ label, min, worst })
  }

  const onSurfaces = (names) =>
    names.flatMap((n) => surf.map((bg, i) => [n, col(n), bg, `surface-${i}`]))

  group('text', TEXT_MIN, onSurfaces(['text-1', 'text-2', 'text-3']))
  group('accent text', TEXT_MIN, onSurfaces(['accent']))
  group('amounts', TEXT_MIN, onSurfaces(['positive', 'negative', 'warning', 'info']))

  const fills = colorsIn(resolve(vars['accent-fill']))
  group('on accent', TEXT_MIN, [
    ...fills.map((f, i) => [`accent-contrast`, col('accent-contrast'), over(f, s0), `accent-fill[${i}]`]),
    ['negative-contrast', col('negative-contrast'), col('negative'), 'negative'],
    ['warning-contrast', col('warning-contrast'), col('warning'), 'warning'],
  ])

  // Chips and notices sit on cards (surface-1), inset wells (surface-2) and dialogs (surface-3).
  const softPairs = []
  for (const i of [1, 2, 3]) {
    const soft = (k) => over(col(k), surf[i])
    softPairs.push(['text-1', col('text-1'), soft('accent-soft'), `accent-soft@surface-${i}`])
    softPairs.push(['text-2', col('text-2'), soft('accent-soft'), `accent-soft@surface-${i}`])
    for (const n of ['accent', 'negative', 'positive', 'warning', 'info']) {
      softPairs.push([n, col(n), soft(`${n}-soft`), `${n}-soft@surface-${i}`])
    }
  }
  group('on soft', TEXT_MIN, softPairs)

  // .accent-text paints text with this fill (the hero figure, "Paisa" in headings): every gradient stop counts.
  const textFills = colorsIn(resolve(vars['accent-text-fill']))
  if (!textFills.length) fails.push(`${themeName}/${mode}: accent-text-fill has no colour`)
  group('accent fill text', TEXT_MIN, textFills.flatMap((f, k) => [0, 1].map((i) => [`accent-text-fill[${k}]`, f, surf[i], `surface-${i}`])))

  // WCAG 1.4.11: the outline of a field must be 3:1 against what it sits on.
  // Decorative rules still have to be there: a hairline that matches its surface is a missing rule.
  group('hairline', 1.05, [
    ...[1, 3].map((i) => ['border-1', col('border-1'), surf[i], `surface-${i}`]),
    ...[1, 3].map((i) => ['border-2', col('border-2'), surf[i], `surface-${i}`]),
  ])
  for (const i of [1, 3]) {
    const r = ratio(over(col('border-2'), surf[i]), surf[i])
    if (r < 1.4) fails.push(`${themeName}/${mode}: border-2 on surface-${i} = ${r.toFixed(2)} (< 1.4)`)
  }

  group('input border', GRAPHIC_MIN, [0, 1, 2, 3].map((i) => ['border-input', col('border-input'), surf[i], `surface-${i}`]))

  const charts = [1, 2, 3, 4, 5, 6, 7, 8].map((i) => `chart-${i}`).concat('chart-other')
  group('charts', GRAPHIC_MIN, charts.flatMap((n) => [0, 1, 3].map((i) => [n, col(n), surf[i], `surface-${i}`])))
  group('focus', GRAPHIC_MIN, [0, 1, 2, 3].map((i) => ['accent', col('accent'), surf[i], `surface-${i}`]))
  return { rows, fails }
}

// --key prints the five ratios quoted in each token file header.
function keyRatios(vars) {
  const col = (k) => parseColor(vars[k])
  const s0 = col('surface-0')
  const surf = [0, 1, 2, 3].map((i) => over(col(`surface-${i}`), s0))
  const r = (fg, bg) => ratio(over(fg, bg), bg)
  const fill = colorsIn(vars['accent-fill']).map((c) => over(c, s0))
  const amounts = ['positive', 'negative', 'warning', 'info'].flatMap((n) => surf.map((s) => r(col(n), s)))
  return [
    r(col('text-1'), surf[0]),
    r(col('text-3'), surf[2]),
    r(col('accent'), surf[1]),
    Math.min(...fill.map((f) => r(col('accent-contrast'), f))),
    Math.min(...amounts),
  ].map((v) => v.toFixed(1))
}

const themes = loadThemes()
const names = Object.keys(themes)
const expected = ['classic', 'fintech', 'ledger', 'soft', 'swiss']
const allFails = []
if (JSON.stringify([...names].sort()) !== JSON.stringify(expected)) {
  allFails.push(`expected themes ${expected.join(', ')}, found ${names.join(', ')}`)
}

const pad = (s, n) => String(s).padEnd(n)
console.log(`${pad('theme/mode', 16)}${['text', 'accent text', 'amounts', 'on accent', 'on soft', 'accent fill text', 'hairline', 'input border', 'charts', 'focus'].map((s) => pad(s, 17)).join('')}`)
for (const name of names.sort()) {
  for (const mode of ['light', 'dark']) {
    const vars = themes[name][mode] && { ...themes[name].base, ...themes[name][mode] }
    if (!vars) {
      allFails.push(`${name}: no ${mode} block`)
      continue
    }
    if (process.argv.includes('--key')) console.log(`KEY ${name} ${mode} ${keyRatios(vars).join(' ')}`)
    const { rows, fails } = checkMode(name, mode, vars)
    allFails.push(...fails)
    console.log(`${pad(`${name}/${mode}`, 16)}${rows.map((r) => pad(r.worst.r.toFixed(2) + (r.worst.r < r.min ? '!' : ''), 17)).join('')}`)
  }
}
// The picker swatches are copies of three tokens per theme and mode; they must not drift.
{
  const css = readFileSync(join(tokenDir, 'swatches.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
  const blocks = [...css.matchAll(/\.theme-swatch\[data-theme='([a-z]+)'\]\s*\{([^}]*)\}/g)]
  for (const t of expected) {
    const n = blocks.filter((b) => b[1] === t).length
    if (n !== 1) allFails.push(`swatches.css: expected exactly one block for ${t}, found ${n}`)
  }
  for (const [, name, body] of blocks) {
    const sw = {}
    for (const d of body.matchAll(/--sw-([a-z]+)-([a-z]+)\s*:\s*([^;]+);/g)) sw[`${d[1]}-${d[2]}`] = d[3].trim()
    for (const mode of ['light', 'dark']) {
      const vars = themes[name]?.[mode]
      if (!vars) continue
      const want = { bg: vars['surface-0'], ink: vars['text-1'], accent: vars['accent-fill'].match(/#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)/)[0] }
      for (const [k, v] of Object.entries(want)) {
        if (sw[`${mode}-${k}`]?.toLowerCase() !== v.toLowerCase()) allFails.push(`swatches.css: ${name} ${mode} ${k} is ${sw[`${mode}-${k}`]}, theme has ${v}`)
      }
    }
  }
}

console.log('(each cell is the worst ratio in its group; text/amounts/on accent/on soft need 4.5, accent fill text needs 4.5; input border, charts and focus need 3)')

if (allFails.length) {
  console.error(`\ncheck-contrast: ${allFails.length} failure(s)`)
  for (const f of allFails) console.error(`  ${f}`)
  process.exit(1)
}
console.log('check-contrast: ok')
