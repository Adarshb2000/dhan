import { Fragment } from 'react'
import CategoryProgress from './CategoryProgress.jsx'
import { formatMoney } from '../../utils/money.js'
import { categoryKind } from '../../utils/categoryKind.js'

// Smallest drag target: a gap inside a sibling list. Dropping here means
// "place the dragged node at this index among these siblings" — either a
// reorder (same parent) or a move-with-position (different parent). The
// index semantics match the backend's insert-at-index `sort_order`.
export function DropZone({ index, parentId, zone, onZoneDragOver, onZoneDragLeave, onZoneDrop }) {
  const active = zone && zone.parentId === parentId && zone.index === index
  return (
    <div
      className={`category-drop-zone${active ? ' category-drop-zone--active' : ''}`}
      onDragOver={(e) => onZoneDragOver(e, parentId, index)}
      onDragLeave={onZoneDragLeave}
      onDrop={(e) => onZoneDrop(e, parentId, index)}
    />
  )
}

function SpendText({ node }) {
  if (categoryKind(node.path) === 'income') {
    // Spend figures only ever cover expenses; label the income root instead of showing a misleading 0.
    return node.path === 'income' ? <span className="amount category-node__spent muted">income, not counted as spend</span> : null
  }
  const limit = node.spending_limit
  const classes = ['category-node__spent']
  if (limit != null) classes.push(`category-node__spent--${node.limit_status}`)
  return (
    <span className={classes.join(' ')}>
      {formatMoney(Number(node.spent))}
      {limit != null && (
        <span className="category-node__limit"> / {formatMoney(Number(limit))}</span>
      )}
    </span>
  )
}

export default function CategoryNode({
  node,
  depth,
  isExpanded, // function: (id) => boolean
  onToggle,
  onAddChild,
  onEdit,
  onDelete,
  isRoot,
  draggedId,
  dragState,
  dropZone,
  onDragStart,
  onDragEnd,
  onNodeDragOver,
  onNodeDragLeave,
  onNodeDrop,
  onZoneDragOver,
  onZoneDragLeave,
  onZoneDrop,
}) {
  const children = node.children || []
  const open = isExpanded(node.id)
  const rowDragging = draggedId === node.id
  const rowDropTarget = dragState === node.id
  const canDropHere = draggedId != null && draggedId !== node.id && !rowDragging
  const hasLimit = node.limit_status != null && node.limit_status !== 'none'

  return (
    <li className="category-node">
      <div
        onClick={node.is_leaf ? undefined : () => onToggle(node.id)}
        className={`category-node__row${node.is_leaf ? '' : ' category-node__row--expandable'}${rowDragging ? ' category-node__row--dragging' : ''}${
          rowDropTarget ? ' category-node__row--drop-target' : ''
        }`}
        style={{ paddingLeft: `calc(var(--space-2) + ${depth * 18}px)` }}
        draggable
        onDragStart={(e) => onDragStart(e, node)}
        onDragEnd={onDragEnd}
        onDragOver={(e) => canDropHere && onNodeDragOver(e, node)}
        onDragLeave={onNodeDragLeave}
        onDrop={(e) => canDropHere && onNodeDrop(e, node)}
      >
        {node.is_leaf ? (
          <span className="category-node__caret category-node__caret--leaf" aria-hidden="true" />
        ) : (
          <button
            type="button"
            className="category-node__caret"
            onClick={(e) => {
              e.stopPropagation()
              onToggle(node.id)
            }}
            aria-expanded={open}
            aria-label={`${open ? 'Collapse' : 'Expand'} ${node.name}`}
          >
            <span className="category-node__chevron" aria-hidden="true" />
          </button>
        )}

        <span className="category-node__name">
          {node.icon && <span className="icon-emoji" aria-hidden="true">{node.icon}</span>}
          {node.name}
        </span>

        <SpendText node={node} />

        <div className="category-node__actions">
          {!isRoot && (
            <button type="button" className="category-node__action" onClick={(e) => { e.stopPropagation(); onAddChild(node) }} aria-label={`Add child under ${node.name}`}>
              +
            </button>
          )}
          <button type="button" className="category-node__action" onClick={(e) => { e.stopPropagation(); onEdit(node) }} aria-label={`Edit ${node.name}`}>
            ✎
          </button>
          {!isRoot && (
            <button type="button" className="category-node__action category-node__action--negative" onClick={(e) => { e.stopPropagation(); onDelete(node) }} aria-label={`Delete ${node.name}`}>
              ×
            </button>
          )}
        </div>
      </div>

      {hasLimit && (
        <div className="category-node__progress" style={{ paddingLeft: `calc(var(--space-6) + ${depth * 18}px)` }}>
          <CategoryProgress percentUsed={node.limit_used_pct} status={node.limit_status} />
        </div>
      )}

      {!node.is_leaf && open && (
        <ul className="category-node__children">
          <DropZone index={0} parentId={node.id} zone={dropZone} onZoneDragOver={onZoneDragOver} onZoneDragLeave={onZoneDragLeave} onZoneDrop={onZoneDrop} />
          {children.map((child, index) => (
            <Fragment key={child.id}>
              {index > 0 && (
                <DropZone index={index} parentId={node.id} zone={dropZone} onZoneDragOver={onZoneDragOver} onZoneDragLeave={onZoneDragLeave} onZoneDrop={onZoneDrop} />
              )}
              <CategoryNode
                node={child}
                depth={depth + 1}
                isExpanded={isExpanded}
                onToggle={onToggle}
                onAddChild={onAddChild}
                onEdit={onEdit}
                onDelete={onDelete}
                isRoot={false}
                draggedId={draggedId}
                dragState={dragState}
                dropZone={dropZone}
                onDragStart={onDragStart}
                onDragEnd={onDragEnd}
                onNodeDragOver={onNodeDragOver}
                onNodeDragLeave={onNodeDragLeave}
                onNodeDrop={onNodeDrop}
                onZoneDragOver={onZoneDragOver}
                onZoneDragLeave={onZoneDragLeave}
                onZoneDrop={onZoneDrop}
              />
            </Fragment>
          ))}
          <DropZone index={children.length} parentId={node.id} zone={dropZone} onZoneDragOver={onZoneDragOver} onZoneDragLeave={onZoneDragLeave} onZoneDrop={onZoneDrop} />
        </ul>
      )}
    </li>
  )
}
