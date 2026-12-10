// Horizontal progress bar (the shared .progress). Band colour comes from the API's `status`
// (ok/warning/over), never recomputed here (NEXT_TASK.md §E26).
export default function BudgetProgress({ percentUsed, status, label }) {
  const clamped = Math.min(100, Math.max(0, percentUsed || 0))
  return (
    <div
      className="progress budget-progress"
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(clamped)}
    >
      <div
        className={`progress__fill budget-progress__value${status === 'warning' ? ' progress__fill--warning' : ''}${status === 'over' ? ' progress__fill--over' : ''}`}
        style={{ width: `${clamped}%` }}
      />
    </div>
  )
}
