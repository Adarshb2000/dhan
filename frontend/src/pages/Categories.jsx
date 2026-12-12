import { useToast } from '../context/ToastContext.jsx'
import { useCallback, useEffect, useState } from 'react'
import { getAggregatedTree, createCategory, updateCategory, moveCategory, deleteCategory } from '../api/categories.js'
import CategoryTree from '../components/categories/CategoryTree.jsx'
import CategoryForm from '../components/categories/CategoryForm.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import '../components/categories/Categories.css'

function todayIso() {
  const now = new Date()
  const month = String(now.getMonth() + 1).padStart(2, '0')
  const day = String(now.getDate()).padStart(2, '0')
  return `${now.getFullYear()}-${month}-${day}`
}

function daysAgoIso(days) {
  const d = new Date()
  d.setDate(d.getDate() - days)
  const month = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${d.getFullYear()}-${month}-${day}`
}

// "Last 30 days" while the range is the page's default, else the dates: the totals count confirmed (approved)
// expenses inside it, and say so.
function rangeLabel(from, to) {
  if (from === daysAgoIso(30) && to === todayIso()) return 'Last 30 days'
  if (from && to) return `${from} to ${to}`
  if (from) return `Since ${from}`
  if (to) return `Up to ${to}`
  return 'All time'
}

export default function Categories() {
  const toast = useToast()
  const [from, setFrom] = useState(() => daysAgoIso(30))
  const [to, setTo] = useState(() => todayIso())
  const [tree, setTree] = useState(null)
  const [error, setError] = useState('')
  const [form, setForm] = useState(null) // { mode: 'create' | 'edit', category, presetParentId }

  const load = useCallback(async () => {
    setError('')
    try {
      const data = await getAggregatedTree({ from: from || undefined, to: to || undefined })
      setTree(data)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load categories.')
    }
  }, [from, to])

  useEffect(() => {
    load()
  }, [load])

  function handleReorder(categoryId, sortOrder) {
    updateCategory(categoryId, { sort_order: sortOrder })
      .then(load)
      .catch((err) => toast.fromError(err, 'Could not reorder.'))
  }

  function handleReparent(categoryId, parentId, sortOrder) {
    const payload = { parent_id: parentId }
    if (sortOrder != null) payload.sort_order = sortOrder
    moveCategory(categoryId, payload)
      .then(load)
      .catch((err) => toast.fromError(err, 'Could not move category.'))
  }

  async function handleSave(payload) {
    const editing = form.mode === 'edit'
    if (editing) {
      await updateCategory(form.category.id, payload)
    } else {
      await createCategory(payload)
    }
    setForm(null)
    await load()
    toast.success(editing ? 'Category saved' : 'Category created')
  }

  function handleDelete(category) {
    if (!window.confirm(`Delete "${category.name}" and its children?`)) return
    deleteCategory(category.id)
      .then(load)
      .then(() => toast.success('Category deleted'))
      .catch((err) => toast.fromError(err, 'Could not delete category.'))
  }

  return (
    <div className="page-container page-container--narrow">
      <div className="page-header">
        <h1 className="page-title">Categories</h1>
        <div className="page-header__actions">
          <button
            type="button"
            className="btn btn-primary btn-sm"
            onClick={() => setForm({ mode: 'create', category: null, presetParentId: '' })}
          >
            + New root category
          </button>
        </div>
      </div>

      <p className="cat-range-note" data-testid="cat-range-note">
        {rangeLabel(from, to)} · approved spends only
      </p>

      <div className="cat-date-range">
        <div className="form-field">
          <label htmlFor="cat-from">From</label>
          <input id="cat-from" type="date" value={from} onChange={(e) => setFrom(e.target.value)} />
        </div>
        <div className="form-field">
          <label htmlFor="cat-to">To</label>
          <input id="cat-to" type="date" value={to} onChange={(e) => setTo(e.target.value)} />
        </div>
      </div>

      {error && <div className="form-error cat-error">{error}</div>}

      {!tree && !error && <Skeleton count={5} height={44} />}

      {tree && tree.length === 0 && (
        <EmptyState
          title="No categories yet"
          hint="Create a root category to organise your spending."
          actionLabel="New root category"
          onAction={() => setForm({ mode: 'create', category: null, presetParentId: '' })}
        />
      )}

      {tree && tree.length > 0 && (
        <div className="card animate-fade-in cat-tree-card">
          <CategoryTree
            roots={tree}
            onReorder={handleReorder}
            onReparent={handleReparent}
            onAddChild={(node) => setForm({ mode: 'create', category: null, presetParentId: node.id })}
            onEdit={(node) => setForm({ mode: 'edit', category: node })}
            onDelete={handleDelete}
          />
        </div>
      )}

      {form && (
        <CategoryForm
          category={form.category}
          presetParentId={form.presetParentId}
          onClose={() => setForm(null)}
          onSaved={handleSave}
        />
      )}
    </div>
  )
}
