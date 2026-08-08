export default function Placeholder({ title, description }) {
  return (
    <div className="page-container">
      <h1 className="section-title">{title}</h1>
      <div className="glass animate-fade-in" style={{ padding: 'var(--space-6)' }}>
        <p style={{ color: 'var(--text-secondary)' }}>{description}</p>
        <p style={{ color: 'var(--text-muted)', marginTop: 'var(--space-2)', fontSize: 'var(--font-size-sm)' }}>
          Coming in a later phase.
        </p>
      </div>
    </div>
  )
}
