import { useCallback, useEffect, useState } from 'react'
import { listTags, createTag, updateTag, deleteTag } from '../api/tags.js'
import TagBadge from '../components/tags/TagBadge.jsx'
import TagForm from '../components/tags/TagForm.jsx'
import '../components/tags/Tags.css'

export default function Tags() {
  const [tags, setTags] = useState(null)
  const [error, setError] = useState('')
  const [form, setForm] = useState(null) // { tag } | null
  const [confirmDeleteId, setConfirmDeleteId] = useState(null)

  const load = useCallback(async () => {
    setError('')
    try {
      const data = await listTags()
      setTags(data)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load tags.')
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  async function handleSave(payload) {
    if (form?.tag) {
      await updateTag(form.tag.id, payload)
    } else {
      await createTag(payload)
    }
    setForm(null)
    await load()
  }

  function handleConfirmDelete(tag) {
    if (!tag) {
      setConfirmDeleteId(null)
      return
    }
    deleteTag(tag.id)
      .then(load)
      .catch((err) => setError(err.response?.data?.detail || 'Could not delete tag.'))
      .finally(() => setConfirmDeleteId(null))
  }

  return (
    <div className="page-container">
      <h1 className="section-title">Tags</h1>

      <p className="muted" style={{ marginBottom: 'var(--space-4)' }}>
        Tap a tag to see its transactions.
      </p>

      {error && <div className="form-error" style={{ marginBottom: 'var(--space-4)' }}>{error}</div>}

      {!tags && !error && <p className="muted">Loading…</p>}

      {tags && tags.length === 0 && (
        <div className="glass" style={{ padding: 'var(--space-8)', textAlign: 'center', color: 'var(--text-muted)' }}>
          No tags yet. Create one to label your transactions.
        </div>
      )}

      {tags && tags.length > 0 && (
        <div className="tags-grid animate-fade-in">
          {tags.map((tag) => (
            <TagBadge
              key={tag.id}
              tag={tag}
              confirmDeleteId={confirmDeleteId}
              onEdit={() => setForm({ tag })}
              onDelete={() => setConfirmDeleteId(tag.id)}
              onConfirmDelete={handleConfirmDelete}
            />
          ))}
        </div>
      )}

      <button
        type="button"
        className="btn btn-ghost btn-block"
        style={{ marginTop: 'var(--space-4)' }}
        onClick={() => setForm({ tag: null })}
      >
        + New tag
      </button>

      {form && <TagForm tag={form.tag} onClose={() => setForm(null)} onSaved={handleSave} />}
    </div>
  )
}
