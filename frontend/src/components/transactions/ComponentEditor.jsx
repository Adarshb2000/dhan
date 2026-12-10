import { useMemo } from 'react'
import CategoryPicker from './CategoryPicker.jsx'
import { categoriesOfKind } from '../../utils/categoryKind.js'

// `kind` ('expense' | 'income') limits the picker to that tree, so an income never
// gets an expense category and vice versa.
export default function ComponentEditor({ categories, kind = 'expense', components, onChange }) {
  const options = useMemo(() => categoriesOfKind(categories, kind), [categories, kind])
  function update(index, patch) {
    onChange(components.map((component, i) => (i === index ? { ...component, ...patch } : component)))
  }

  function remove(index) {
    onChange(components.filter((_, i) => i !== index))
  }

  function add() {
    onChange([...components, { category_id: null, amount: '', description: '' }])
  }

  return (
    <div className="component-editor">
      {components.map((component, index) => (
        <div key={index} className="component-editor__row glass">
          <div className="component-editor__row-head">
            <span className="component-editor__row-title">Item {index + 1}</span>
            <button
              type="button"
              className="component-editor__remove"
              onClick={() => remove(index)}
              aria-label={`Remove item ${index + 1}`}
            >
              ×
            </button>
          </div>
          <div className="form-row">
            <div className="form-field">
              <label htmlFor={`component-amount-${index}`}>Amount</label>
              <input
                id={`component-amount-${index}`}
                type="number"
                step="0.01"
                min="0"
                value={component.amount}
                onChange={(e) => update(index, { amount: e.target.value })}
                placeholder="0.00"
              />
            </div>
            <div className="form-field">
              <span className="component-editor__label">Category</span>
              <CategoryPicker
                categories={options}
                value={component.category_id}
                onChange={(categoryId) => update(index, { category_id: categoryId })}
              />
            </div>
          </div>
          <div className="form-field">
            <label htmlFor={`component-desc-${index}`}>Description</label>
            <input
              id={`component-desc-${index}`}
              value={component.description}
              onChange={(e) => update(index, { description: e.target.value })}
              maxLength={255}
              placeholder="Optional"
            />
          </div>
        </div>
      ))}
      <button type="button" className="btn btn-secondary btn-block" onClick={add}>
        + Add item
      </button>
    </div>
  )
}
