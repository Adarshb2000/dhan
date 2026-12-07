import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import { NETWORK_ERROR_EVENT, NETWORK_OK_EVENT } from '../api/client.js'
import { isIos, isStandalone } from '../utils/pwa.js'

const IOS_HINT_KEY = 'paisa_ios_hint_dismissed'
const PwaContext = createContext(null)

// Connectivity (navigator.onLine + online/offline events + axios network-error
// flag) and install handling (beforeinstallprompt; one-time iOS hint).
export function PwaProvider({ children }) {
  const [browserOnline, setBrowserOnline] = useState(() => navigator.onLine)
  const [requestFailed, setRequestFailed] = useState(false)
  const [installEvent, setInstallEvent] = useState(null)
  const [iosHintDismissed, setIosHintDismissed] = useState(() => localStorage.getItem(IOS_HINT_KEY) === '1')

  useEffect(() => {
    const onOnline = () => {
      setBrowserOnline(true)
      setRequestFailed(false)
    }
    const onOffline = () => setBrowserOnline(false)
    const onFail = () => setRequestFailed(true)
    const onOk = () => setRequestFailed(false)
    const onPrompt = (e) => {
      e.preventDefault()
      setInstallEvent(e)
    }
    const onInstalled = () => setInstallEvent(null)
    window.addEventListener('online', onOnline)
    window.addEventListener('offline', onOffline)
    window.addEventListener(NETWORK_ERROR_EVENT, onFail)
    window.addEventListener(NETWORK_OK_EVENT, onOk)
    window.addEventListener('beforeinstallprompt', onPrompt)
    window.addEventListener('appinstalled', onInstalled)
    return () => {
      window.removeEventListener('online', onOnline)
      window.removeEventListener('offline', onOffline)
      window.removeEventListener(NETWORK_ERROR_EVENT, onFail)
      window.removeEventListener(NETWORK_OK_EVENT, onOk)
      window.removeEventListener('beforeinstallprompt', onPrompt)
      window.removeEventListener('appinstalled', onInstalled)
    }
  }, [])

  const promptInstall = useCallback(async () => {
    if (!installEvent) return
    installEvent.prompt()
    try {
      await installEvent.userChoice
    } finally {
      setInstallEvent(null)
    }
  }, [installEvent])

  const dismissIosHint = useCallback(() => {
    localStorage.setItem(IOS_HINT_KEY, '1')
    setIosHintDismissed(true)
  }, [])

  const value = useMemo(
    () => ({
      online: browserOnline && !requestFailed,
      canInstall: Boolean(installEvent),
      promptInstall,
      showIosHint: isIos() && !isStandalone() && !iosHintDismissed,
      dismissIosHint,
    }),
    [browserOnline, requestFailed, installEvent, promptInstall, iosHintDismissed, dismissIosHint],
  )
  return <PwaContext.Provider value={value}>{children}</PwaContext.Provider>
}

export function usePwa() {
  const ctx = useContext(PwaContext)
  if (!ctx) throw new Error('usePwa must be used within a PwaProvider')
  return ctx
}
