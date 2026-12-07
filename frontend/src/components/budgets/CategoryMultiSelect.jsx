import { useMemo } from 'react'

// Multi-select of LEAF-only categories for budgets.
//
// NEXT_TASK.md §E22: "reuse components/transactions/CategoryPicker.jsx if it
// can take a multiple prop; otherwise wrap it, do not fork it." CategoryPicker
// is single-select (leaves only) and lives in a Phase 2 file we may not edit,
// so this wraps the same flat `categories` data as a simple checkbox list —
// no copy of CategoryPicker's internals, and leaves are filtered up front
// (the backend rejects non-leaves with 422 anyway).
import { categoryKind } from '../../utils/categoryKind.js'

export default function CategoryMultiSelect({ categories, value, onChange }) {
  const leaves = useMemo(
    () =>
      categories
        .filter((cat) => cat.is_leaf && categoryKind(cat.path) === 'expense') // budgets cap spend only
        .sort((a, b) => a.path.localeCompare(b.path)),
    [categories]
  )

  function toggle(categoryId) {
    if (value.includes(categoryId)) {
      onChange(value.filter((id) => id !== categoryId))
    } else {
      onChange([...value, categoryId])
    }
  }

  return (
    <div className="budget-form__categories">
      {leaves.length === 0 && <span className="muted">Loading categories…</span>}
      {leaves.map((cat) => (
        <label key={cat.id} className="budget-form__category">
          <input
            type="checkbox"
            checked={value.includes(cat.id)}
            onChange={() => toggle(cat.id)}
          />
          <span style={{ paddingLeft: `${cat.level * 14}px` }}>{cat.name}</span>
        </label>
      ))}
    </div>
  )
}
