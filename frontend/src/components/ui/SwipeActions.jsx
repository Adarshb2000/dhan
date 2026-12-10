import { useRef, useState } from 'react'
import { haptic } from '../../utils/haptics.js'
import './SwipeActions.css'

const THRESHOLD = 64
const MAX_DRAG = 96
const MOVE_SLOP = 6

// Swipe right past THRESHOLD = edit, swipe left past THRESHOLD = delete.
// The row always snaps back on release. Pointer events only; touch-action:
// pan-y leaves vertical scrolling to the browser. Visible Edit/Delete buttons
// are the non-swipe fallback (always shown for fine pointers, and on focus).
export default function SwipeActions({
  onEdit,
  onDelete,
  editLabel = 'Edit',
  deleteLabel = 'Delete',
  fallback = true,
  layout = 'overlay', // 'row': buttons inline in a full-width list row; 'card': a second row in a grid card; else an overlay
  disabled = false,
  children,
}) {
  const [dx, setDx] = useState(0)
  const [dragging, setDragging] = useState(false)
  const start = useRef(null)
  const moved = useRef(false)

  function onPointerDown(e) {
    if (disabled || e.pointerType === 'mouse') return
    // Never hijack gestures that start on a control or an editable field
    // (text selection, slider/select drags, caret placement).
    if (e.target.closest('button, input, select, textarea, [contenteditable]')) return
    start.current = { x: e.clientX, y: e.clientY, locked: false }
    moved.current = false
  }

  function onPointerMove(e) {
    const s = start.current
    if (!s) return
    const deltaX = e.clientX - s.x
    const deltaY = e.clientY - s.y
    if (!s.locked) {
      if (Math.abs(deltaY) > MOVE_SLOP && Math.abs(deltaY) > Math.abs(deltaX)) {
        start.current = null
        return
      }
      if (Math.abs(deltaX) < MOVE_SLOP) return
      s.locked = true
      setDragging(true)
      e.currentTarget.setPointerCapture?.(e.pointerId)
    }
    moved.current = true
    setDx(Math.max(-MAX_DRAG, Math.min(MAX_DRAG, deltaX)))
  }

  function finish(commit) {
    const s = start.current
    start.current = null
    if (!s?.locked) return
    setDragging(false)
    const final = dx
    setDx(0) // snap back, always
    if (!commit) return
    if (final >= THRESHOLD && onEdit) {
      haptic()
      onEdit()
    } else if (final <= -THRESHOLD && onDelete) {
      haptic()
      onDelete()
    }
  }

  // A drag must not be followed by the click that navigates the inner link.
  function onClickCapture(e) {
    if (moved.current) {
      e.preventDefault()
      e.stopPropagation()
      moved.current = false
    }
  }

  return (
    <div className={`swipe-row swipe-row--${layout}${dragging ? ' swipe-row--active' : ''}`}>
      <div className="swipe-row__bg" aria-hidden="true">
        <span className="swipe-row__bg-edit">{onEdit ? editLabel : ''}</span>
        <span className="swipe-row__bg-delete">{onDelete ? deleteLabel : ''}</span>
      </div>
      <div
        className={`swipe-row__content${dragging ? ' swipe-row__content--dragging' : ''}`}
        style={{ transform: dx ? `translateX(${dx}px)` : undefined }}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={() => finish(true)}
        onPointerCancel={() => finish(false)}
        onClickCapture={onClickCapture}
      >
        <div className="swipe-row__main">{children}</div>
        {fallback && (
          <div className="swipe-row__fallback">
            {onEdit && (
              <button type="button" className="swipe-row__btn" onClick={onEdit}>
                {editLabel}
              </button>
            )}
            {onDelete && (
              <button type="button" className="swipe-row__btn swipe-row__btn--negative" onClick={onDelete}>
                {deleteLabel}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
