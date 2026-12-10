import { useEffect, useRef } from 'react'
import { updateProfile } from '../api/auth.js'
import { LEGACY_KEY, legacyMode, useTheme } from './ThemeContext.jsx'
import { useAuth } from './AuthContext.jsx'

// Keeps the theme in step with the signed-in user's saved choice. Renders nothing.
//
// It acts only on a FRESH user (userFresh: the user came from the server in this page load). The copy kept
// in localStorage can be stale, and acting on it would overwrite a real server choice or flash the default
// theme. Until then the choice cached on this device simply stays.
//
// - The server value wins: it is applied and cached. When it already equals what is showing (the echo of a
//   change just made in Settings) nothing is re-applied.
// - When the server has no choice yet, the old pre-Phase-21 "paisa_theme" key (light or dark) is mapped ONCE
//   to Classic in that mode, saved to the server, and the key is removed. With no such key the user gets the
//   default: Ledger in System mode.
export default function ThemeSync() {
  const { user, userFresh, updateUser } = useAuth()
  const { name, mode, setChoice } = useTheme()
  const lastKey = useRef(null)
  const showing = useRef({ name, mode })
  showing.current = { name, mode }

  const id = user?.id
  const serverName = user?.theme_name ?? null
  const serverMode = user?.theme_mode ?? null

  useEffect(() => {
    if (!id || !userFresh) {
      if (!id) lastKey.current = null
      return
    }
    const key = `${id}:${serverName}:${serverMode}`
    if (lastKey.current === key) return
    lastKey.current = key

    const apply = (choice) => {
      const cur = showing.current
      if (cur.name !== choice.name || cur.mode !== choice.mode) setChoice(choice)
    }

    if (serverName || serverMode) {
      apply({ name: serverName ?? 'ledger', mode: serverMode ?? 'system' })
      localStorage.removeItem(LEGACY_KEY)
      return
    }
    const legacy = legacyMode()
    if (legacy) {
      const choice = { name: 'classic', mode: legacy }
      apply(choice)
      updateProfile({ theme_name: choice.name, theme_mode: choice.mode })
        .then((fresh) => {
          localStorage.removeItem(LEGACY_KEY)
          updateUser(fresh)
        })
        .catch(() => {
          // Offline or the server said no: keep the key, so the next sign-in tries again.
        })
      return
    }
    apply({ name: 'ledger', mode: 'system' }) // the defaults
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, userFresh, serverName, serverMode])

  return null
}
