import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import { listRequests } from '../api/admin.js'
import { useAuth } from './AuthContext.jsx'

const AccessRequestsContext = createContext({ requests: [], refresh: async () => {} })

// Pending access and password requests, for the navigation badge, the dashboard notice and the Users page. Fetched on
// app load and on window focus, for admins only. It waits for a user that came from the server: the stored copy may
// still say "admin" after that was taken away.
export function AccessRequestsProvider({ children }) {
  const { user, userFresh } = useAuth()
  const enabled = Boolean(userFresh && user?.is_admin)
  const [requests, setRequests] = useState([])

  const refresh = useCallback(async () => {
    if (!enabled) return
    try {
      setRequests(await listRequests())
    } catch {
      // the badge is best-effort
    }
  }, [enabled])

  useEffect(() => {
    if (!enabled) {
      setRequests([])
      return undefined
    }
    refresh()
    window.addEventListener('focus', refresh)
    return () => window.removeEventListener('focus', refresh)
  }, [enabled, refresh])

  const value = useMemo(() => ({ requests, refresh }), [requests, refresh])
  return <AccessRequestsContext.Provider value={value}>{children}</AccessRequestsContext.Provider>
}

export function useAccessRequests() {
  return useContext(AccessRequestsContext)
}
