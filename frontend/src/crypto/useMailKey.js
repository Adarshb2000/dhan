import { useCallback, useEffect, useState } from 'react'
import { getMailAddress, getMailKey } from '../api/mail.js'
import { useAuth } from '../context/AuthContext.jsx'
import { mailCryptoSupported } from './mailCrypto.js'
import { loadMailKey, mailKeySettled, unwrapAndStore } from './keyStore.js'
import { rewrapHeldPasskey } from './passkeys.js'

// Finds the stored mail key for the signed-in user.
// state: 'loading' | 'disabled' | 'unsupported' | 'locked' | 'ready' | 'error'
// 'locked' means no stored key matches the server's key_id (for example IndexedDB was cleared): call unlock(password).
export function useMailKey() {
  const { user } = useAuth()
  const [state, setState] = useState('loading')
  const [bundle, setBundle] = useState(null)
  const [mailKey, setMailKey] = useState(null)

  useEffect(() => {
    let cancelled = false
    async function run() {
      try {
        const address = await getMailAddress()
        if (cancelled) return
        if (!address.enabled) return setState('disabled')
        if (!(await mailCryptoSupported())) return setState('unsupported')
        await mailKeySettled()
        const current = await getMailKey()
        if (cancelled) return
        if (!current) return setState('error')
        const stored = await loadMailKey(user.id, current.key_id)
        if (cancelled) return
        if (stored) {
          setMailKey(stored)
          return setState('ready')
        }
        setBundle(current)
        setState('locked')
      } catch {
        if (!cancelled) setState('error')
      }
    }
    run()
    return () => {
      cancelled = true
    }
  }, [user.id])

  // Throws WrongKeyPassword on a wrong password. The password is not kept.
  const unlock = useCallback(
    async (password) => {
      const stored = await unwrapAndStore(user.id, bundle, password)
      setMailKey(stored)
      setState('ready')
      // Signed in with a passkey that could not open the Inbox: wrap the key for it now, so the next sign-in can.
      rewrapHeldPasskey(bundle, password)
    },
    [user.id, bundle],
  )

  return { state, mailKey, unlock }
}
