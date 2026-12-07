import './Skeleton.css'

// Shimmer placeholder. `count` rows of `height`; purely decorative.
export default function Skeleton({ count = 3, height = 56, className = '' }) {
  return (
    <div className={`skeleton-stack ${className}`} aria-busy="true" aria-label="Loading">
      {Array.from({ length: count }, (_, i) => (
        <div key={i} className="skeleton glass" style={{ height }} />
      ))}
    </div>
  )
}
