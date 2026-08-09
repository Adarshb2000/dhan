import { useEffect, useMemo, useRef, useState } from 'react'

function buildTree(categories) {
  const nodes = categories.map((cat) => ({ ...cat, children: [] }))
  const byId = new Map(nodes.map((node) => [node.id, node]))
  const roots = []
  for (const node of nodes) {
    if (node.parent_id && byId.has(node.parent_id)) {
      byId.get(node.parent_id).children.push(node)
    } else {
      roots.push(node)
    }
  }
  const sortChildren = (list) => {
    list.sort((a, b) => a.sort_order - b.sort_order)
    list.forEach((node) => sortChildren(node.children))
  }
  sortChildren(roots)
  return roots
}

export default function CategoryPicker({ categories, value, onChange, placeholder = 'Select category' }) {
  const [open, setOpen] = useState(false)
  const [expanded, setExpanded] = useState(() => new Set())
  const rootRef = useRef(null)

  const tree = useMemo(() => buildTree(categories), [categories])
  const selected = categories.find((cat) => cat.id === value)

  useEffect(() => {
    if (categories.length > 0) {
      setExpanded(new Set(categories.filter((cat) => !cat.is_leaf).map((cat) => cat.id)))
    }
  }, [categories])

  useEffect(() => {
    function handleClickOutside(e) {
      if (rootRef.current && !rootRef.current.contains(e.target)) setOpen(false)
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [])

  function toggleBranch(id) {
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  function renderNode(node, depth) {
    const isExpanded = expanded.has(node.id)
    return (
      <div key={node.id}>
        <button
          type="button"
          className={`category-tree__row${node.is_leaf ? ' category-tree__row--leaf' : ''}${
            node.id === value ? ' category-tree__row--selected' : ''
          }`}
          style={{ paddingLeft: `calc(var(--space-3) + ${depth * 16}px)` }}
          onClick={() => {
            if (node.is_leaf) {
              onChange(node.id)
              setOpen(false)
            } else {
              toggleBranch(node.id)
            }
          }}
        >
          <span className="category-tree__marker" aria-hidden="true">
            {node.is_leaf ? '·' : isExpanded ? '▾' : '▸'}
          </span>
          <span className="category-tree__name">{node.name}</span>
        </button>
        {!node.is_leaf && isExpanded && node.children.map((child) => renderNode(child, depth + 1))}
      </div>
    )
  }

  return (
    <div className="category-picker" ref={rootRef}>
      <button
        type="button"
        className={`category-picker__trigger${selected ? ' category-picker__trigger--filled' : ''}`}
        onClick={() => setOpen((prev) => !prev)}
      >
        <span className="category-picker__label">{selected ? selected.name : placeholder}</span>
        <span className="category-picker__caret" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>
      {open && (
        <div className="category-picker__panel glass-strong">
          {categories.length === 0 && <div className="muted">Loading categories…</div>}
          {categories.length > 0 && tree.map((node) => renderNode(node, 0))}
        </div>
      )}
    </div>
  )
}
