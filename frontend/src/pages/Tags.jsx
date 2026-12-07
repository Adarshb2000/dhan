import { useCallback, useEffect, useState } from 'react'
import { listTags, createTag, updateTag, deleteTag } from '../api/tags.js'
import TagBadge from '../components/tags/TagBadge.jsx'
import TagForm from '../components/tags/TagForm.jsx'
import SwipeActions from '../components/ui/SwipeActions.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import { useToast } from '../context/ToastContext.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import '../components/tags/Tags.css'

export default function Tags() {
  const toast = useToast()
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
    const editing = Boolean(form?.tag)
    if (editing) {
      await updateTag(form.tag.id, payload)
    } else {
      await createTag(payload)
    }
    setForm(null)
    await load()
    toast.success(editing ? 'Tag saved' : 'Tag created')
  }

  function handleConfirmDelete(tag) {
    if (!tag) {
      setConfirmDeleteId(null)
      return
    }
    deleteTag(tag.id)
      .then(load)
      .then(() => toast.success('Tag deleted'))
      .catch((err) => toast.fromError(err, 'Could not delete tag.'))
      .finally(() => setConfirmDeleteId(null))
  }

  return (
    <div className="page-container">
      <h1 className="section-title">Tags</h1>

      <p className="muted" style={{ marginBottom: 'var(--space-4)' }}>
        Tap a tag to see its transactions.
      </p>

      {error && <div className="form-error" style={{ marginBottom: 'var(--space-4)' }}>{error}</div>}

      <PullToRefresh onRefresh={load}>
        {!tags && !error && <Skeleton count={4} height={48} />}

        {tags && tags.length === 0 && (
          <EmptyState
            title="No tags yet"
            hint="Create one to label your transactions."
            actionLabel="New tag"
            onAction={() => setForm({ tag: null })}
          />
        )}

        {tags && tags.length > 0 && (
          <div className="tags-grid animate-fade-in">
            {tags.map((tag) => (
              <SwipeActions
                key={tag.id}
                fallback={false}
                onEdit={() => setForm({ tag })}
                onDelete={() => setConfirmDeleteId(tag.id)}
              >
                <TagBadge
                  tag={tag}
                  confirmDeleteId={confirmDeleteId}
                  onEdit={() => setForm({ tag })}
                  onDelete={() => setConfirmDeleteId(tag.id)}
                  onConfirmDelete={handleConfirmDelete}
                />
              </SwipeActions>
            ))}
          </div>
        )}
      </PullToRefresh>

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
