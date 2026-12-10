import './EmptyState.css'

export default function EmptyState({ title, hint, actionLabel, onAction }) {
  return (
    <div className="empty-state glass animate-fade-in">
      <svg
        className="empty-state__art"
        viewBox="0 0 96 96"
        width="96"
        height="96"
        fill="none"
        aria-hidden="true"
      >
        <defs>
          <linearGradient id="empty-grad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stopColor="var(--chart-1)" />
            <stop offset="1" stopColor="var(--chart-2)" />
          </linearGradient>
        </defs>
        <circle cx="48" cy="48" r="40" stroke="url(#empty-grad)" strokeWidth="2" strokeDasharray="4 6" />
        <rect x="26" y="34" width="44" height="30" rx="6" stroke="url(#empty-grad)" strokeWidth="3" />
        <path d="M26 44h44" stroke="url(#empty-grad)" strokeWidth="3" />
        <circle cx="60" cy="54" r="3" fill="url(#empty-grad)" />
      </svg>
      <h2 className="empty-state__title">{title}</h2>
      {hint && <p className="empty-state__hint">{hint}</p>}
      {actionLabel && onAction && (
        <button type="button" className="btn btn-primary" onClick={onAction}>
          {actionLabel}
        </button>
      )}
    </div>
  )
}
