import { useState } from 'react'
import Modal from '../ui/Modal.jsx'
import EmojiPicker from '../ui/EmojiPicker.jsx'

const PRESET_COLORS = ['#4ECDC4', '#45B7D1', '#F7DC6F', '#E74C3C', '#9B59B6', '#2ECC71', '#E67E22', '#A78BFA', '#22D3EE', '#F5F5FA']

export default function TagForm({ tag, onClose, onSaved }) {
  const isEdit = Boolean(tag)
  const [name, setName] = useState(tag?.name || '')
  const [color, setColor] = useState(tag?.color || PRESET_COLORS[0])
  const [icon, setIcon] = useState(tag?.icon || '')
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const hexValid = /^#[0-9A-Fa-f]{6}$/.test(color)
  const canSubmit = name.trim() !== '' && hexValid

  async function handleSubmit() {
    setError('')
    setSubmitting(true)
    try {
      await onSaved({ name: name.trim(), color, icon: icon || null })
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not save tag.')
      setSubmitting(false)
    }
  }

  return (
    <Modal title={isEdit ? 'Edit tag' : 'New tag'} onClose={onClose}>
      <div className="tag-form">
        <div className="form-field">
          <label htmlFor="tag-name">Name</label>
          <input
            id="tag-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="gym"
            autoFocus
          />
        </div>

        <div className="form-field">
          <label htmlFor="tag-icon">Icon</label>
          <EmojiPicker id="tag-icon" label="Tag icon" value={icon} onChange={setIcon} />
        </div>

        <div className="form-field">
          <label htmlFor="tag-color">Colour</label>
          <div className="tag-form__color-row">
            <input
              id="tag-color"
              type="color"
              value={hexValid ? color : '#000000'}
              onChange={(e) => setColor(e.target.value)}
            />
            <input
              type="text"
              value={color}
              onChange={(e) => setColor(e.target.value)}
              placeholder="#RRGGBB"
              maxLength={7}
            />
          </div>
          {!hexValid && <p className="tag-form__hint">Colour must be a hex code like #4ECDC4.</p>}
        </div>

        <div className="tag-form__presets">
          {PRESET_COLORS.map((c) => (
            <button
              key={c}
              type="button"
              className={`tag-form__swatch${color.toLowerCase() === c.toLowerCase() ? ' tag-form__swatch--active' : ''}`}
              style={{ backgroundColor: c }}
              onClick={() => setColor(c)}
              aria-label={`Use ${c}`}
            />
          ))}
        </div>

        {error && <div className="form-error">{error}</div>}

        <div className="modal__actions">
          <button type="button" className="btn btn-secondary" onClick={onClose}>
            Cancel
          </button>
          <button type="button" className="btn btn-primary" onClick={handleSubmit} disabled={submitting || !canSubmit}>
            {submitting ? 'Saving…' : isEdit ? 'Save' : 'Create'}
          </button>
        </div>
      </div>
    </Modal>
  )
}
