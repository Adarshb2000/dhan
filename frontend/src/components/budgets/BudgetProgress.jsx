// Animated progress ring. Band colour comes from the API's `status`
// (ok/warning/over) — never recomputed here (NEXT_TASK.md §E26).
export default function BudgetProgress({ percentUsed, status }) {
  const radius = 26
  const circumference = 2 * Math.PI * radius
  const clamped = Math.min(100, Math.max(0, percentUsed || 0))
  const dashOffset = circumference * (1 - clamped / 100)

  return (
    <div className={`budget-progress budget-progress--${status}`} role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(clamped)}>
      <svg viewBox="0 0 64 64" className="budget-progress__ring">
        <circle cx="32" cy="32" r={radius} className="budget-progress__track" />
        <circle
          cx="32"
          cy="32"
          r={radius}
          className="budget-progress__value"
          strokeDasharray={circumference}
          strokeDashoffset={dashOffset}
        />
      </svg>
      <span className="budget-progress__label">{Math.round(clamped)}%</span>
    </div>
  )
}
