import { useCallback, useEffect, useRef, useState } from 'react'
import {
  listBudgets,
  createBudget,
  updateBudget,
  deleteBudget,
  getBudgetSuggestions,
  applyBudgetSuggestions,
  autoSetupBudgets,
} from '../api/budgets.js'
import { listCategories } from '../api/categories.js'
import BudgetCard from '../components/budgets/BudgetCard.jsx'
import BudgetForm from '../components/budgets/BudgetForm.jsx'
import SuggestionsSheet from '../components/budgets/SuggestionsSheet.jsx'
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
  const [autoDone, setAutoDone] = useState(false) // starter budgets are tried once, before the list is drawn
  const [suggest, setSuggest] = useState(null) // the suggestions, for the button and the sheet
  const [sheet, setSheet] = useState(false)
  const autoStarted = useRef(false)

  useEffect(() => {
    if (autoStarted.current) return
    autoStarted.current = true
    autoSetupBudgets()
      .then((made) => {
        if (made.length > 0) toast.success('Budgets set from your last 3 months. Edit any of them.')
      })
      .catch(() => {})
      .finally(() => setAutoDone(true))
  }, [toast])

  const loadSuggestions = useCallback(() => {
    getBudgetSuggestions()
      .then(setSuggest)
      .catch(() => setSuggest(null))
  }, [])

  useEffect(() => {
    if (autoDone) loadSuggestions()
  }, [autoDone, loadSuggestions])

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
    if (autoDone) load()
  }, [load, reloadKey, autoDone])

  async function handleSuggestions(picks) {
    const made = await applyBudgetSuggestions(picks)
    setSheet(false)
    await load()
    loadSuggestions()
    toast.success(made.length === 1 ? 'Budget created' : `${made.length} budgets created`)
  }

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
    <div className="page-container page-container--wide">
      <div className="page-header">
        <h1 className="page-title">Budgets</h1>
        <div className="page-header__actions">
          <button type="button" className="btn btn-primary btn-sm" onClick={() => setForm({ budget: null })}>
            + New budget
          </button>
        </div>
      </div>

      <div className="budgets-toolbar">
        <label className="budgets-toggle">
          <input
            type="checkbox"
            checked={includeInactive}
            onChange={(e) => setIncludeInactive(e.target.checked)}
          />
          Show paused
        </label>
        <div className="budgets-suggest">
          <button type="button" className="btn btn-secondary btn-sm" disabled={!suggest?.ready} onClick={() => setSheet(true)}>
            Set budgets from my spending
          </button>
        </div>
      </div>
      {suggest && !suggest.ready && (
        <p className="budgets-hint">Available once you have a full month of spending to go on.</p>
      )}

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

      {sheet && suggest && (
        <SuggestionsSheet
          data={suggest}
          currency={user?.default_currency || 'INR'}
          onClose={() => setSheet(false)}
          onCreate={handleSuggestions}
        />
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
