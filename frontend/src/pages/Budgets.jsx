import { useCallback, useEffect, useState } from 'react'
import { listBudgets, createBudget, updateBudget, deleteBudget } from '../api/budgets.js'
import { listCategories } from '../api/categories.js'
import BudgetCard from '../components/budgets/BudgetCard.jsx'
import BudgetForm from '../components/budgets/BudgetForm.jsx'
import SwipeActions from '../components/ui/SwipeActions.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import { useToast } from '../context/ToastContext.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import '../components/budgets/Budgets.css'

export default function Budgets() {
  const { user } = useAuth()
  const toast = useToast()
  const [budgets, setBudgets] = useState(null)
  const [categories, setCategories] = useState([])
  const [includeInactive, setIncludeInactive] = useState(false)
  const [error, setError] = useState('')
  const [form, setForm] = useState(null) // { budget } | null
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    listCategories().then(setCategories).catch(() => {})
  }, [])

  const load = useCallback(async () => {
    setError('')
    try {
      const data = await listBudgets({ includeInactive })
      setBudgets(data)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load budgets.')
    }
  }, [includeInactive])

  useEffect(() => {
    load()
  }, [load, reloadKey])

  async function handleSave(payload) {
    const editing = Boolean(form?.budget)
    if (editing) {
      await updateBudget(form.budget.id, payload)
    } else {
      await createBudget(payload)
    }
    setForm(null)
    await load()
    toast.success(editing ? 'Budget saved' : 'Budget created')
  }

  function handleDelete(budget) {
    if (!window.confirm(`Delete budget "${budget.name}"?`)) return
    deleteBudget(budget.id)
      .then(load)
      .then(() => toast.success('Budget deleted'))
      .catch((err) => toast.fromError(err, 'Could not delete budget.'))
  }

  function handleToggleActive(budget) {
    updateBudget(budget.id, { is_active: !budget.is_active })
      .then(load)
      .then(() => toast.success(budget.is_active ? 'Budget paused' : 'Budget resumed'))
      .catch((err) => toast.fromError(err, 'Could not update budget.'))
  }

  return (
    <div className="page-container">
      <h1 className="section-title">Budgets</h1>

      <div className="budgets-toolbar">
        <label className="budgets-toggle">
          <input
            type="checkbox"
            checked={includeInactive}
            onChange={(e) => setIncludeInactive(e.target.checked)}
          />
          Show paused
        </label>
        <button type="button" className="btn btn-primary" onClick={() => setForm({ budget: null })}>
          + New budget
        </button>
      </div>

      {error && <div className="form-error">{error}</div>}

      <PullToRefresh onRefresh={load}>
        {!budgets && !error && <Skeleton count={3} height={110} />}

        {budgets && budgets.length === 0 && (
          <EmptyState
            title="No budgets yet"
            hint="Create one to track spending by category."
            actionLabel="New budget"
            onAction={() => setForm({ budget: null })}
          />
        )}

        {budgets && budgets.length > 0 && (
          <div className="budgets-list">
            {budgets.map((budget) => (
              <SwipeActions
                key={budget.id}
                fallback={false}
                onEdit={() => setForm({ budget })}
                onDelete={() => handleDelete(budget)}
              >
                <BudgetCard
                  budget={budget}
                  currency={user?.default_currency || 'INR'}
                  onEdit={() => setForm({ budget })}
                  onDelete={handleDelete}
                  onToggleActive={handleToggleActive}
                />
              </SwipeActions>
            ))}
          </div>
        )}
      </PullToRefresh>

      {form && (
        <BudgetForm
          categories={categories}
          budget={form.budget}
          onClose={() => setForm(null)}
          onSaved={handleSave}
        />
      )}
    </div>
  )
}
