import { createContext, useContext, useEffect, useMemo, useState } from 'react'
import api, { setUnauthorizedHandler } from '../api/client.js'
import { clearAppCaches } from '../utils/pwa.js'

const TOKEN_KEY = 'paisa_token'
const USER_KEY = 'paisa_user'

const AuthContext = createContext(null)

export function AuthProvider({ children }) {
  const [token, setToken] = useState(() => localStorage.getItem(TOKEN_KEY))
  const [user, setUser] = useState(() => {
    const raw = localStorage.getItem(USER_KEY)
    try {
      return raw ? JSON.parse(raw) : null
    } catch {
      return null
    }
  })
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    setUnauthorizedHandler(clearSession)
    return () => setUnauthorizedHandler(null)
  }, [])

  function clearSession() {
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem(USER_KEY)
    clearAppCaches()
    setToken(null)
    setUser(null)
  }

  async function login(email, password) {
    setLoading(true)
    try {
      const { data } = await api.post('/auth/login', { email, password })
      persistSession(data)
      return data
    } finally {
      setLoading(false)
    }
  }

  async function register(payload) {
    setLoading(true)
    try {
      const { data } = await api.post('/auth/register', payload)
      persistSession(data)
      return data
    } finally {
      setLoading(false)
    }
  }

  function logout() {
    clearSession()
  }

  // Profile edits: keep the stored user in step with the server's response.
  function updateUser(next) {
    localStorage.setItem(USER_KEY, JSON.stringify(next))
    setUser(next)
  }

  function persistSession(data) {
    localStorage.setItem(TOKEN_KEY, data.access_token)
    localStorage.setItem(USER_KEY, JSON.stringify(data.user))
    setToken(data.access_token)
    setUser(data.user)
  }

  const value = useMemo(
    () => ({ token, user, loading, login, register, logout, updateUser, isAuthenticated: Boolean(token) }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [token, user, loading],
  )

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used within an AuthProvider')
  return ctx
}
