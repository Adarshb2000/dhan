import { createContext, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { getAuthConfig, getMe } from '../api/auth.js'
import api, { setPasswordChangeHandler, setUnauthorizedHandler } from '../api/client.js'
import { passkeyLoginOptions, passkeyLoginVerify } from '../api/passkeys.js'
import { deleteMailKeys, storeMailKeyInBackground, storePasskeyKeyInBackground } from '../crypto/keyStore.js'
import { passkeyKek, unwrapFromPasskey } from '../crypto/mailCrypto.js'
import { forgetPasskeyKek, getPasskey, holdPasskeyKek } from '../crypto/passkeys.js'
import { deviceId } from '../utils/device.js'
import { clearAppCaches } from '../utils/pwa.js'

const TOKEN_KEY = 'paisa_token'
const USER_KEY = 'paisa_user'

const AuthContext = createContext(null)

export function AuthProvider({ children }) {
  const [token, setToken] = useState(() => localStorage.getItem(TOKEN_KEY))
  // The token this tab is using, readable from the 401 handler (registered once, so its own `token` is out of date).
  const tokenRef = useRef(token)
  tokenRef.current = token
  const [user, setUser] = useState(() => {
    const raw = localStorage.getItem(USER_KEY)
    try {
      return raw ? JSON.parse(raw) : null
    } catch {
      return null
    }
  })
  const [loading, setLoading] = useState(false)
  // True once `user` came from the server in this page load (GET /auth/me, a sign-in, or a saved profile).
  // The copy kept in localStorage can be stale (a theme chosen on another device since), so anything that
  // acts on server-owned fields must wait for this.
  const [userFresh, setUserFresh] = useState(false)
  // A session ended in this page load (expired or logged out): the app then shows the login form, not the public page.
  const [sessionEnded, setSessionEnded] = useState(false)
  // null until GET /auth/config answers; the sign-up link stays hidden meanwhile.
  const [allowSignup, setAllowSignup] = useState(null)
  // Server email is set up: an admin can email a set-password link instead of handing over a password.
  const [emailEnabled, setEmailEnabled] = useState(false)
  // Passkeys can be used on this server's address (PUBLIC_URL is https, or localhost).
  const [passkeysEnabled, setPasskeysEnabled] = useState(false)

  useEffect(() => {
    setUnauthorizedHandler(clearSession)
    // A 403 password_change_required from any call: flag the user so the app redirects.
    setPasswordChangeHandler(() => setUser((u) => (u && !u.must_change_password ? withFlag(u) : u)))
    return () => {
      setUnauthorizedHandler(null)
      setPasswordChangeHandler(null)
    }
  }, [])

  useEffect(() => {
    getAuthConfig()
      .then((cfg) => {
        setAllowSignup(Boolean(cfg.allow_signup))
        setEmailEnabled(Boolean(cfg.email_enabled))
        setPasskeysEnabled(Boolean(cfg.passkeys_enabled))
      })
      .catch(() => setAllowSignup(false))
  }, [])

  // Refresh the stored user once per load: the admin may have changed flags or reset the password.
  useEffect(() => {
    if (!token) return
    getMe()
      .then((fresh) => updateUser(fresh))
      .catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token])

  function withFlag(u) {
    const next = { ...u, must_change_password: true }
    localStorage.setItem(USER_KEY, JSON.stringify(next))
    return next
  }

  function clearSession() {
    // A wrong password is a 401 too, but there was no session to end. Ask this tab, not localStorage: another tab
    // that saw the same session expire has already cleared that.
    if (tokenRef.current) setSessionEnded(true)
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem(USER_KEY)
    clearAppCaches()
    deleteMailKeys()
    forgetPasskeyKek()
    setToken(null)
    setUser(null)
    setUserFresh(false)
  }

  async function login(username, password) {
    setLoading(true)
    try {
      const { data } = await api.post('/auth/login', { username, password, device_id: deviceId() })
      persistSession(data, password)
      return data
    } finally {
      setLoading(false)
    }
  }

  // Passkey sign-in. `mediation: 'conditional'` waits behind the username field's autofill; `signal` cancels it.
  async function loginWithPasskey({ signal, mediation } = {}) {
    const options = await passkeyLoginOptions()
    const { credential, prf } = await getPasskey(options, { signal, mediation })
    setLoading(true)
    try {
      const data = await passkeyLoginVerify(credential, deviceId())
      persistSession(data, null)
      openInboxWithPasskey(data, prf)
      return data
    } finally {
      setLoading(false)
    }
  }

  // The PRF output opens the passkey's wrap of the mail key (non-extractable, stored like the password path does).
  // No wrap, or one that does not open: the key made from the PRF output is held in this tab, so the Inbox's password
  // unlock can wrap the key for this passkey. No PRF output: nothing to do, the Inbox asks for the password.
  function openInboxWithPasskey(data, prf) {
    const { passkey, mail_key: bundle, user: who } = data
    if (!prf || !passkey?.prf_salt || !bundle) return
    if (passkey.mail_key_wrapped && passkey.mail_key_id === bundle.key_id) {
      storePasskeyKeyInBackground(who.id, bundle.key_id, bundle.public_key, async () => {
        try {
          return await unwrapFromPasskey(await passkeyKek(prf, passkey.prf_salt), bundle.key_id, passkey.mail_key_wrapped)
        } catch (err) {
          holdPasskeyKek(passkey.id, prf, passkey.prf_salt)
          throw err
        }
      })
    } else {
      holdPasskeyKek(passkey.id, prf, passkey.prf_salt)
    }
  }

  async function register(payload) {
    setLoading(true)
    try {
      const { data } = await api.post('/auth/register', payload)
      persistSession(data, payload.password)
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
    setUserFresh(true)
  }

  // `password` is the one the user just typed. It is used once, in memory, to unwrap the mail key in the
  // background (a failure never blocks sign-in), and is never stored.
  function persistSession(data, password, onlyIfNeeded = false) {
    storeMailKeyInBackground(data.user?.id, data.mail_key, password, { onlyIfNeeded })
    localStorage.setItem(TOKEN_KEY, data.access_token)
    localStorage.setItem(USER_KEY, JSON.stringify(data.user))
    setToken(data.access_token)
    setUser(data.user)
    setUserFresh(true)
    setSessionEnded(false)
  }

  const value = useMemo(
    () => ({
      token,
      user,
      userFresh,
      loading,
      allowSignup,
      emailEnabled,
      passkeysEnabled,
      sessionEnded,
      login,
      loginWithPasskey,
      register,
      logout,
      updateUser,
      // Store a session returned by the server after changing credentials. The key keeps its key_id
      // on a password change, so a key already stored is kept; `password` is the new one.
      applySession: (data, password) => persistSession(data, password, true),
      // Store a session from a set-password link: the mail key is a new one, so it replaces any stored key.
      signInWithLink: (data, password) => persistSession(data, password),
      isAuthenticated: Boolean(token),
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [token, user, userFresh, loading, allowSignup, emailEnabled, passkeysEnabled, sessionEnded],
  )

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used within an AuthProvider')
  return ctx
}
