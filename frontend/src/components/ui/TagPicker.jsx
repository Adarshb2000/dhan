// The one tag picker: tags as wrapping toggle chips (dot + name). Used by the transaction form, the Review edit
// form and the transaction filters, so eleven tags take two or three rows, not eleven.
export default function TagPicker({ tags, selected, onToggle, label = 'Tags' }) {
  if (tags.length === 0) return <span className="muted">No tags available.</span>
  return (
    <div className="chip-list tag-picker" role="group" aria-label={label}>
      {tags.map((tag) => (
        <button
          key={tag.id}
          type="button"
          className="chip tag-chip"
          aria-pressed={selected.includes(tag.id)}
          onClick={() => onToggle(tag.id)}
        >
          <span className="tag-chip__dot" style={{ backgroundColor: tag.color }} aria-hidden="true" />
          <span className="tag-chip__name">
            {tag.icon && <span className="icon-emoji" aria-hidden="true">{tag.icon}</span>}
            {tag.name}
          </span>
        </button>
      ))}
    </div>
  )
}
