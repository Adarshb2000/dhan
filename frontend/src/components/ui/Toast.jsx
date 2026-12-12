import './Toast.css'

// Errors use role="alert" (assertive); the rest are polite status messages.
export default function Toast({ toasts, onDismiss, onPause, onResume }) {
  return (
    <div className="toast-region" aria-live="polite">
      {toasts.map((t) => (
        <div
          key={t.id}
          className={`toast toast--${t.kind}`}
          role={t.kind === 'error' ? 'alert' : 'status'}
          // A toast with a button stays while the pointer or keyboard focus is on it.
          onMouseEnter={t.action ? () => onPause(t.id) : undefined}
          onMouseLeave={t.action ? () => onResume(t.id) : undefined}
          onFocus={t.action ? () => onPause(t.id) : undefined}
          onBlur={t.action ? (e) => !e.currentTarget.contains(e.relatedTarget) && onResume(t.id) : undefined}
        >
          <span className="toast__msg">{t.message}</span>
          {t.action && (
            <button
              type="button"
              className="toast__action"
              onClick={() => {
                onDismiss(t.id)
                t.action.onClick()
              }}
            >
              {t.action.label}
            </button>
          )}
          <button type="button" className="toast__close" onClick={() => onDismiss(t.id)} aria-label="Dismiss">
            ×
          </button>
        </div>
      ))}
    </div>
  )
}
