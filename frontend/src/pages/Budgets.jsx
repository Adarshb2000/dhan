import { useCallback, useEffect, useState } from 'react'
import { listBudgets, createBudget, updateBudget, deleteBudget } from '../api/budgets.js'
import { listCategories } from '../api/categories.js'
import BudgetCard from '../components/budgets/BudgetCard.jsx'
import BudgetForm from '../components/budgets/BudgetForm.jsx'
import '../components/budgets/Budgets.css'

export default function Budgets() {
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
    if (form?.budget) {
      await updateBudget(form.budget.id, payload)
    } else {
      await createBudget(payload)
    }
    setForm(null)
    await load()
  }

  function handleDelete(budget) {
    if (!window.confirm(`Delete budget "${budget.name}"?`)) return
    deleteBudget(budget.id)
      .then(load)
      .catch((err) => setError(err.response?.data?.detail || 'Could not delete budget.'))
  }

  function handleToggleActive(budget) {
    updateBudget(budget.id, { is_active: !budget.is_active })
      .then(load)
      .catch((err) => setError(err.response?.data?.detail || 'Could not update budget.'))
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

      {!budgets && !error && <p className="muted">Loading…</p>}

      {budgets && budgets.length === 0 && (
        <div className="glass" style={{ padding: 'var(--space-8)', textAlign: 'center', color: 'var(--text-muted)' }}>
          No budgets yet. Create one to track spending by category.
        </div>
      )}

      {budgets && budgets.length > 0 && (
        <div className="budgets-list">
          {budgets.map((budget) => (
            <BudgetCard
              key={budget.id}
              budget={budget}
              onEdit={() => setForm({ budget })}
              onDelete={handleDelete}
              onToggleActive={handleToggleActive}
            />
          ))}
        </div>
      )}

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
