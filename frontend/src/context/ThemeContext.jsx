import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useState } from 'react'

// The theme engine. A choice is {name, mode}:
//   name  one of THEMES (the look: colours, fonts, radius, shadows)
//   mode  'light', 'dark' or 'system' (follow the device live)
// It is applied as data-theme-name and data-mode on <html>; the token files under src/styles/tokens key off
// those. data-mode is always the RESOLVED mode (light or dark). The choice is cached in localStorage so the
// inline script in index.html can apply it before React mounts (no flash); the server copy
// (users.theme_name / users.theme_mode) wins on sign-in, see ThemeSync.

export const THEMES = [
  { id: 'ledger', label: 'Ledger', hint: 'Paper and ink' },
  { id: 'fintech', label: 'Fintech', hint: 'Near-black, one bold colour' },
  { id: 'swiss', label: 'Swiss', hint: 'Strict grid, one red' },
  { id: 'soft', label: 'Soft', hint: 'Rounded and friendly' },
  { id: 'classic', label: 'Classic', hint: 'The original glass look' },
]
export const MODES = [
  { id: 'light', label: 'Light' },
  { id: 'dark', label: 'Dark' },
  { id: 'system', label: 'System' },
]
export const DEFAULT_CHOICE = { name: 'ledger', mode: 'system' }

export const CACHE_KEY = 'paisa_theme_v2'
// The key the pre-Phase-21 app used ('light' or 'dark'). Read once, see ThemeSync, then removed.
export const LEGACY_KEY = 'paisa_theme'

const NAMES = THEMES.map((t) => t.id)
const MODE_IDS = MODES.map((m) => m.id)

export function validChoice(c) {
  return {
    name: c && NAMES.includes(c.name) ? c.name : DEFAULT_CHOICE.name,
    mode: c && MODE_IDS.includes(c.mode) ? c.mode : DEFAULT_CHOICE.mode,
  }
}

export function legacyMode() {
  try {
    const v = localStorage.getItem(LEGACY_KEY)
    return v === 'light' || v === 'dark' ? v : null
  } catch {
    return null
  }
}

function readCache() {
  try {
    const raw = localStorage.getItem(CACHE_KEY)
    if (raw) return validChoice(JSON.parse(raw))
    // No new-style cache yet: an old light/dark choice becomes Classic in that mode, so the look is kept.
    const legacy = legacyMode()
    if (legacy) return { name: 'classic', mode: legacy }
  } catch {
    /* storage unavailable: fall through to the default */
  }
  return DEFAULT_CHOICE
}

function writeCache(choice) {
  try {
    localStorage.setItem(CACHE_KEY, JSON.stringify(choice))
  } catch {
    /* private mode: the choice just is not remembered on this device */
  }
}

function systemMode() {
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

function resolveMode(mode) {
  return mode === 'system' ? systemMode() : mode
}

// Set the attributes and the browser chrome colour. Synchronous on purpose: anything that reads computed
// tokens right after a change (useChartColors) must see the new theme.
function applyToDocument(name, resolved) {
  const root = document.documentElement
  root.dataset.themeName = name
  root.dataset.mode = resolved
  const meta = document.querySelector('meta[name="theme-color"]')
  if (meta) {
    const surface = getComputedStyle(root).getPropertyValue('--surface-0').trim()
    if (surface) meta.setAttribute('content', surface)
  }
}

const ThemeContext = createContext(null)

export function ThemeProvider({ children }) {
  const [choice, setChoiceState] = useState(readCache)
  const [resolved, setResolved] = useState(() => resolveMode(choice.mode))

  // Follow the device while the mode is System.
  useEffect(() => {
    if (choice.mode !== 'system' || !window.matchMedia) return undefined
    const mq = window.matchMedia('(prefers-color-scheme: dark)')
    const onChange = () => {
      const next = mq.matches ? 'dark' : 'light'
      applyToDocument(choice.name, next)
      setResolved(next)
    }
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [choice.mode, choice.name])

  useLayoutEffect(() => {
    applyToDocument(choice.name, resolved)
    writeCache(choice) // also turns a legacy or default choice into a real cache entry
  }, [choice, resolved])

  // Apply a choice now and remember it on this device. Does not talk to the server (Settings does that).
  const setChoice = useCallback((next) => {
    const merged = validChoice(next)
    const r = resolveMode(merged.mode)
    applyToDocument(merged.name, r)
    writeCache(merged)
    setChoiceState(merged)
    setResolved(r)
  }, [])

  const value = useMemo(
    () => ({ name: choice.name, mode: choice.mode, resolvedMode: resolved, setChoice }),
    [choice, resolved, setChoice],
  )
  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>
}

export function useTheme() {
  const ctx = useContext(ThemeContext)
  if (!ctx) throw new Error('useTheme must be used within a ThemeProvider')
  return ctx
}
