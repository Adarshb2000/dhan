import BudgetProgress from './BudgetProgress.jsx'
import { formatMoney } from '../../utils/format.js'

export default function BudgetCard({ budget, currency = 'INR', onEdit, onDelete, onToggleActive }) {
  const over = budget.status === 'over'
  const remaining = Number(budget.remaining)

  return (
    <div className={`budget-card glass animate-fade-in${budget.is_active ? '' : ' budget-card--inactive'}`}>
      <div className="budget-card__top">
        <div className="budget-card__heading">
          <h3 className="budget-card__name">{budget.name}</h3>
          <span className="budget-card__period">{budget.period_label}</span>
        </div>
        <BudgetProgress percentUsed={budget.percent_used} status={budget.status} />
      </div>

      <div className="budget-card__amounts">
        <span className="budget-card__spent">{formatMoney(Number(budget.spent), currency)}</span>
        <span className="budget-card__of"> of {formatMoney(Number(budget.amount), currency)}</span>
        <span className={`budget-card__remaining budget-card__remaining--${budget.status}`}>
          {over ? `over by ${formatMoney(Math.abs(remaining), currency)}` : `${formatMoney(remaining, currency)} left`}
        </span>
      </div>

      {!budget.is_active && <p className="budget-card__paused">Paused</p>}

      <div className="budget-card__actions">
        <button type="button" className="btn btn-ghost" onClick={() => onToggleActive(budget)}>
          {budget.is_active ? 'Pause' : 'Resume'}
        </button>
        <button type="button" className="btn btn-ghost" onClick={() => onEdit(budget)}>
          Edit
        </button>
        <button type="button" className="btn btn-ghost" onClick={() => onDelete(budget)}>
          Delete
        </button>
      </div>
    </div>
  )
}
