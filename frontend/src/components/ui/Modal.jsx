import { useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import './Modal.css'

export default function Modal({ title, onClose, children }) {
  const dialog = useRef(null)
  // Read during the first render: an autoFocus field is focused at commit, before any effect runs, so reading
  // activeElement in an effect would capture the dialog's own field instead of whatever opened it.
  const opener = useRef(undefined)
  if (opener.current === undefined) opener.current = document.activeElement

  // Focus moves into the dialog on open (unless a field already took it) and returns to the opener on close.
  // If the opener is gone (a menu item that unmounted), it falls back to <main>.
  useEffect(() => {
    const d = dialog.current
    if (d && !d.contains(document.activeElement)) d.focus()
    const from = opener.current
    return () => {
      const target = from && from.isConnected && from !== document.body ? from : document.getElementById('main')
      target?.focus()
    }
  }, [])

  useEffect(() => {
    function onKeyDown(e) {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  // Portal to <body>: a modal opened inside an animated/glass card would otherwise be
  // trapped in that card's stacking context and painted under later siblings.
  return createPortal(
    <div className="modal-overlay" onClick={onClose}>
      <div
        className="modal"
        ref={dialog}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="modal__header">
          <h2 className="modal__title">{title}</h2>
          <button type="button" className="modal__close" onClick={onClose} aria-label="Close">
            ×
          </button>
        </div>
        <div className="modal__body">{children}</div>
      </div>
    </div>,
    document.body,
  )
}
