import { Area, AreaChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { formatMoney } from '../../utils/money.js'

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

function monthLabel(ym) {
  return MONTHS[Number(ym.slice(5, 7)) - 1]
}

function compact(n) {
  return new Intl.NumberFormat('en-IN', { notation: 'compact', maximumFractionDigits: 1 }).format(n)
}

export default function TrendChart({ points, currency }) {
  // Display conversion only; the API did all the arithmetic.
  const data = points.map((p) => ({ month: p.month, label: monthLabel(p.month), spent: Number(p.spent) }))
  const flat = data.every((d) => d.spent === 0) // all zero: a fixed scale instead of recharts' 0-4
  const summary = data.map((d) => `${d.label} ${formatMoney(d.spent, currency)}`).join(', ')

  return (
    <section className="dash-card glass" aria-label="Spending trend">
      <h2 className="dash__title">Spending trend</h2>
      <p className="dash__aside">Last {data.length} months, net of splits</p>
      <div className="chart" role="img" aria-label={`Monthly spending: ${summary}`}>
        <ResponsiveContainer width="100%" height={180}>
          <AreaChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
            <defs>
              <linearGradient id="trend-fill" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="var(--chart-1)" stopOpacity={0.45} />
                <stop offset="100%" stopColor="var(--chart-1)" stopOpacity={0.02} />
              </linearGradient>
            </defs>
            <CartesianGrid stroke="var(--chart-grid)" vertical={false} />
            <XAxis dataKey="label" tick={{ fill: 'var(--text-secondary)', fontSize: 12 }} axisLine={false} tickLine={false} />
            <YAxis width={44} domain={flat ? [0, 1000] : [0, 'auto']} allowDecimals={false} tickFormatter={compact} tick={{ fill: 'var(--text-secondary)', fontSize: 11 }} axisLine={false} tickLine={false} />
            <Tooltip
              formatter={(v) => [formatMoney(v, currency), 'Spent']}
              contentStyle={{ background: 'var(--bg-elevated)', border: '1px solid var(--border-strong)', borderRadius: 8, color: 'var(--text-primary)' }}
              labelStyle={{ color: 'var(--text-secondary)' }}
              itemStyle={{ color: 'var(--text-primary)' }}
            />
            <Area type="monotone" dataKey="spent" stroke="var(--chart-1)" strokeWidth={2} fill="url(#trend-fill)" />
          </AreaChart>
        </ResponsiveContainer>
      </div>
    </section>
  )
}
