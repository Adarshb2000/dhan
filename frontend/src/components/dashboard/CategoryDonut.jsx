import { useState } from 'react'
import { Cell, Pie, PieChart, ResponsiveContainer } from 'recharts'
import { formatMoney } from '../../utils/money.js'

const COLORS = ['var(--chart-1)', 'var(--chart-2)', 'var(--chart-3)', 'var(--chart-4)', 'var(--chart-5)', 'var(--chart-6)']

// Every category the API returns gets a slice (no frontend money arithmetic).
// The first six get distinct palette colours, the tail shares the neutral one;
// the legend gives the exact figures for all of them.
function toSlices(items) {
  return items.map((item, i) => ({
    ...item,
    value: Number(item.spent),
    color: i < COLORS.length ? COLORS[i] : 'var(--chart-other)',
  }))
}

export default function CategoryDonut({ data }) {
  const [selected, setSelected] = useState(null)
  if (!data.items.length) return null
  const slices = toSlices(data.items)
  const active = slices.find((s) => s.category_id === selected) || null
  const summary = slices.map((s) => `${s.name} ${Number(s.percent).toFixed(0)}%`).join(', ')

  return (
    <section className="dash-card glass" aria-label="Spending by category">
      <h2 className="dash__title">Where it went</h2>
      <p className="dash__aside">This month, net of splits</p>
      <div className="donut">
        <div className="donut__chart" role="img" aria-label={`Spending by category: ${summary}`}>
          <ResponsiveContainer width="100%" height={200}>
            <PieChart>
              <Pie
                data={slices}
                dataKey="value"
                nameKey="name"
                innerRadius={58}
                outerRadius={86}
                paddingAngle={2}
                stroke="none"
                onClick={(slice) => setSelected((cur) => (cur === slice.category_id ? null : slice.category_id))}
              >
                {slices.map((s) => (
                  <Cell key={s.category_id} fill={s.color} opacity={active && active.category_id !== s.category_id ? 0.4 : 1} />
                ))}
              </Pie>
            </PieChart>
          </ResponsiveContainer>
          <div className="donut__center" aria-live="polite">
            <span className="donut__center-name">{active ? active.name : 'Total'}</span>
            <span className="donut__center-value">{formatMoney(active ? active.value : data.total, data.currency)}</span>
            {active && <span className="donut__center-pct">{Number(active.percent).toFixed(1)}%</span>}
          </div>
        </div>
        <ul className="donut__legend">
          {slices.map((s) => (
            <li key={s.category_id}>
              <button
                type="button"
                className={`donut__item${active?.category_id === s.category_id ? ' donut__item--active' : ''}`}
                aria-pressed={active?.category_id === s.category_id}
                onClick={() => setSelected((cur) => (cur === s.category_id ? null : s.category_id))}
              >
                <span className="donut__swatch" style={{ background: s.color }} aria-hidden="true" />
                <span className="donut__name">{s.name}</span>
                <span className="donut__amt">{formatMoney(s.value, data.currency)}</span>
              </button>
            </li>
          ))}
        </ul>
      </div>
    </section>
  )
}
