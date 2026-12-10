// One segmented control for every "pick one of a few" choice. `kind="radio"` is a radiogroup (settings),
// `kind="tab"` is a tablist (period, review tabs). The look comes from the shared .segmented classes.
export default function SegmentedControl({ options, value, onChange, kind = 'radio', label, labelledBy, className = '' }) {
  const group = kind === 'tab' ? 'tablist' : 'radiogroup'
  return (
    <div
      className={`segmented ${className}`.trim()}
      role={group}
      aria-label={label}
      aria-labelledby={labelledBy}
      style={{ '--segments': options.length }}
    >
      {options.map((o) => {
        const active = o.value === value
        const aria = kind === 'tab' ? { role: 'tab', 'aria-selected': active } : { role: 'radio', 'aria-checked': active }
        return (
          <button key={o.value} type="button" className="segmented__option" onClick={() => onChange(o.value)} {...aria}>
            {o.label}
          </button>
        )
      })}
    </div>
  )
}
