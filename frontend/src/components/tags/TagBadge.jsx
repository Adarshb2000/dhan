import { useNavigate } from 'react-router-dom'

// A single tag chip. Tapping it deep-links to the filtered transaction list
// (NEXT_TASK.md §E23).
export default function TagBadge({ tag, onEdit, onDelete, onConfirmDelete, confirmDeleteId }) {
  const navigate = useNavigate()
  const confirming = confirmDeleteId === tag.id

  if (confirming) {
    return (
      <div className="tag-badge tag-badge--confirming">
        <span className="tag-badge__prompt">Delete?</span>
        <button type="button" className="tag-badge__confirm" onClick={() => onConfirmDelete(tag)}>
          Yes
        </button>
        <button type="button" className="tag-badge__cancel" onClick={() => onConfirmDelete(null)}>
          No
        </button>
      </div>
    )
  }

  return (
    <div className="tag-badge">
      <button
        type="button"
        className="tag-badge__main"
        onClick={() => navigate(`/transactions?tag_ids=${tag.id}`)}
        title="View transactions with this tag"
      >
        <span className="tag-badge__dot" style={{ backgroundColor: tag.color }} />
        {tag.icon && <span className="icon-emoji" aria-hidden="true">{tag.icon}</span>}
        {tag.name}
      </button>
      <div className="tag-badge__actions">
        <button type="button" className="tag-badge__action" onClick={() => onEdit(tag)} aria-label={`Edit ${tag.name}`}>
          ✎
        </button>
        <button type="button" className="tag-badge__action tag-badge__action--negative" onClick={() => onDelete(tag)} aria-label={`Delete ${tag.name}`}>
          ×
        </button>
      </div>
    </div>
  )
}
