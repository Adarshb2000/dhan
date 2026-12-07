import './Toast.css'

// Errors use role="alert" (assertive); the rest are polite status messages.
export default function Toast({ toasts, onDismiss }) {
  return (
    <div className="toast-region" aria-live="polite">
      {toasts.map((t) => (
        <div
          key={t.id}
          className={`toast toast--${t.kind} glass-strong`}
          role={t.kind === 'error' ? 'alert' : 'status'}
        >
          <span className="toast__msg">{t.message}</span>
          <button type="button" className="toast__close" onClick={() => onDismiss(t.id)} aria-label="Dismiss">
            ×
          </button>
        </div>
      ))}
    </div>
  )
}
