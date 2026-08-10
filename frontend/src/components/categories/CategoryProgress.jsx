// Horizontal spending bar. The band colour comes from the API's
// `limit_status` (ok/warning/over/none) — never recomputed here (NEXT_TASK.md §E26).
export default function CategoryProgress({ percentUsed, status }) {
  if (status === 'none' || percentUsed == null) return null
  const fill = Math.min(100, Math.max(0, percentUsed))
  return (
    <div
      className={`category-progress category-progress--${status}`}
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(fill)}
    >
      <div className="category-progress__fill" style={{ width: `${fill}%` }} />
    </div>
  )
}
