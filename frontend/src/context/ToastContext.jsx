import { createContext, useCallback, useContext, useMemo, useRef, useState } from 'react'
import Toast from '../components/ui/Toast.jsx'

const ToastContext = createContext(null)
const DURATION = { success: 2800, info: 3200, error: 5000 }
const ACTION_DURATION = 10000 // a toast with a button (Undo) stays long enough to be reached

export function ToastProvider({ children }) {
  const [toasts, setToasts] = useState([])
  const nextId = useRef(1)

  const timers = useRef(new Map()) // id -> timeout handle; a toast with a button pauses while hovered or focused

  const dismiss = useCallback((id) => {
    clearTimeout(timers.current.get(id))
    timers.current.delete(id)
    setToasts((list) => list.filter((t) => t.id !== id))
  }, [])

  const schedule = useCallback(
    (id, ms) => {
      clearTimeout(timers.current.get(id))
      timers.current.set(id, setTimeout(() => dismiss(id), ms))
    },
    [dismiss],
  )

  const show = useCallback(
    (kind, message, action = null) => {
      const id = nextId.current++
      setToasts((list) => [...list.slice(-2), { id, kind, message, action }])
      schedule(id, action ? ACTION_DURATION : DURATION[kind] || 3000)
    },
    [schedule],
  )

  const pause = useCallback((id) => clearTimeout(timers.current.get(id)), [])
  const resume = useCallback((id) => schedule(id, ACTION_DURATION), [schedule])

  const api = useMemo(
    () => ({
      success: (m) => show('success', m),
      error: (m) => show('error', m),
      info: (m) => show('info', m),
      // A message with one button (Undo): action = { label, onClick }. Pressing it closes the toast first.
      withAction: (m, action) => show('success', m, action),
      // Convenience: toast a server error detail with a fallback message.
      fromError: (err, fallback) => {
        const detail = err?.response?.data?.detail
        show('error', typeof detail === 'string' ? detail : fallback)
      },
    }),
    [show],
  )

  return (
    <ToastContext.Provider value={api}>
      {children}
      <Toast toasts={toasts} onDismiss={dismiss} onPause={pause} onResume={resume} />
    </ToastContext.Provider>
  )
}

export function useToast() {
  const ctx = useContext(ToastContext)
  if (!ctx) throw new Error('useToast must be used within a ToastProvider')
  return ctx
}
