import { createContext, useCallback, useContext, useMemo, useRef, useState } from 'react'
import Toast from '../components/ui/Toast.jsx'

const ToastContext = createContext(null)
const DURATION = { success: 2800, info: 3200, error: 5000 }

export function ToastProvider({ children }) {
  const [toasts, setToasts] = useState([])
  const nextId = useRef(1)

  const dismiss = useCallback((id) => setToasts((list) => list.filter((t) => t.id !== id)), [])

  const show = useCallback(
    (kind, message) => {
      const id = nextId.current++
      setToasts((list) => [...list.slice(-2), { id, kind, message }])
      setTimeout(() => dismiss(id), DURATION[kind] || 3000)
    },
    [dismiss],
  )

  const api = useMemo(
    () => ({
      success: (m) => show('success', m),
      error: (m) => show('error', m),
      info: (m) => show('info', m),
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
      <Toast toasts={toasts} onDismiss={dismiss} />
    </ToastContext.Provider>
  )
}

export function useToast() {
  const ctx = useContext(ToastContext)
  if (!ctx) throw new Error('useToast must be used within a ToastProvider')
  return ctx
}
