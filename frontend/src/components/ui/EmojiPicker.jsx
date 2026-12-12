import { useId, useMemo, useRef, useState } from 'react'
import { isOneEmoji, searchEmoji } from './emojiData.js'
import './EmojiPicker.css'

const RECENT_KEY = 'paisa.recentEmoji'
const RECENT_MAX = 8

function loadRecent() {
  try {
    const list = JSON.parse(localStorage.getItem(RECENT_KEY) || '[]')
    return Array.isArray(list) ? list.filter((c) => typeof c === 'string').slice(0, RECENT_MAX) : []
  } catch {
    return []
  }
}

function remember(char) {
  try {
    const next = [char, ...loadRecent().filter((c) => c !== char)].slice(0, RECENT_MAX)
    localStorage.setItem(RECENT_KEY, JSON.stringify(next))
  } catch {
    // private mode: recent picks are only a convenience
  }
}

// One emoji as an icon: a searchable grid of bundled emoji (no network), the last few picks, and a field to type or
// paste any other. onChange gets the emoji, or '' for none. The panel opens inline, so it works inside a dialog.
export default function EmojiPicker({ id, label = 'Icon', value, onChange }) {
  const uid = useId()
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [own, setOwn] = useState('')
  const [recent, setRecent] = useState(loadRecent)
  const toggle = useRef(null)
  const shown = useMemo(() => searchEmoji(query), [query])
  const ownBad = own.trim() !== '' && !isOneEmoji(own)

  function pick(char) {
    remember(char)
    setRecent(loadRecent())
    onChange(char)
    close()
  }

  function close() {
    setOpen(false)
    setQuery('')
    setOwn('')
    toggle.current?.focus()
  }

  function applyOwn() {
    if (own.trim() && !ownBad) pick(own.trim())
  }

  return (
    <div className="emoji-picker">
      <div className="emoji-picker__current">
        <button
          ref={toggle}
          type="button"
          id={id}
          className="emoji-picker__toggle"
          aria-expanded={open}
          aria-controls={`${uid}-panel`}
          aria-label={value ? `${label}: ${value}. Change` : `${label}: none. Choose`}
          onClick={() => setOpen((o) => !o)}
        >
          <span className="emoji-picker__preview" aria-hidden="true">
            {value || '＋'}
          </span>
          <span>{value ? 'Change' : 'Choose an emoji'}</span>
        </button>
        {value && (
          <button type="button" className="btn btn-secondary emoji-picker__remove" onClick={() => onChange('')}>
            Remove
          </button>
        )}
      </div>

      {open && (
        <div
          className="emoji-picker__panel glass"
          id={`${uid}-panel`}
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.stopPropagation() // closes the panel, not the dialog it sits in
              close()
            }
          }}
        >
          <input
            autoFocus
            type="search"
            aria-label="Search emoji"
            placeholder="Search: coffee, car, home…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') e.preventDefault() // a search, not the form's submit
            }}
          />
          {recent.length > 0 && query === '' && (
            <div className="emoji-picker__recent">
              <span className="emoji-picker__heading">Recent</span>
              <div className="emoji-picker__row">
                {recent.map((char) => (
                  <button key={char} type="button" className="emoji-picker__cell" aria-label={`Use ${char}`} onClick={() => pick(char)}>
                    {char}
                  </button>
                ))}
              </div>
            </div>
          )}
          <div className="emoji-picker__grid" role="group" aria-label="Emoji">
            {shown.map((e) => (
              <button
                key={e.char}
                type="button"
                className="emoji-picker__cell"
                title={e.words.split(',')[0]}
                aria-label={e.words.split(',')[0]}
                aria-pressed={value === e.char}
                onClick={() => pick(e.char)}
              >
                {e.char}
              </button>
            ))}
            {shown.length === 0 && <p className="muted emoji-picker__none">No emoji match. Type your own below.</p>}
          </div>
          <div className="emoji-picker__own">
            <label htmlFor={`${uid}-own`}>Type your own</label>
            <div className="emoji-picker__own-row">
              <input
                id={`${uid}-own`}
                value={own}
                onChange={(e) => setOwn(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    applyOwn()
                  }
                }}
                aria-invalid={ownBad}
                placeholder="Paste one emoji"
                maxLength={16}
              />
              <button type="button" className="btn btn-secondary" disabled={!own.trim() || ownBad} onClick={applyOwn}>
                Use it
              </button>
            </div>
            {ownBad && <p className="form-error">Use one emoji, not text.</p>}
          </div>
        </div>
      )}
    </div>
  )
}
