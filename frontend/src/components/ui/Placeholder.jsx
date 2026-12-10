export default function Placeholder({ title, description }) {
  return (
    <div className="page-container">
      <h1 className="section-title">{title}</h1>
      <div className="glass animate-fade-in" style={{ padding: 'var(--space-6)' }}>
        <p style={{ color: 'var(--text-2)' }}>{description}</p>
        <p style={{ color: 'var(--text-3)', marginTop: 'var(--space-2)', fontSize: 'var(--fs-sm)' }}>
          Coming in a later phase.
        </p>
      </div>
    </div>
  )
}
