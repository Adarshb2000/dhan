import { useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import './Modal.css'

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

// size="large": a wide dialog (full screen on a phone), for content that needs room such as an opened mail.
// size="side": a panel that slides in from the right on wide screens (a bottom sheet on a phone).
export default function Modal({ title, onClose, children, size }) {
  const dialog = useRef(null)
  // Read during the first render: an autoFocus field is focused at commit, before any effect runs, so reading
  // activeElement in an effect would capture the dialog's own field instead of whatever opened it.
  const opener = useRef(undefined)
  if (opener.current === undefined) opener.current = document.activeElement

  // Focus moves into the dialog on open (unless a field already took it) and returns to the opener on close.
  // If the opener is gone (a menu item that unmounted), it falls back to <main>.
  useEffect(() => {
    const d = dialog.current
    if (d && !d.contains(document.activeElement)) d.focus({ preventScroll: true })
    const from = opener.current
    return () => {
      const target = from && from.isConnected && from !== document.body ? from : document.getElementById('main')
      target?.focus({ preventScroll: true })
    }
  }, [])

  useEffect(() => {
    function onKeyDown(e) {
      // Only the dialog on top reacts: one opened over this one (a mail, a receipt) has its own Escape and Tab.
      const open = document.querySelectorAll('[role="dialog"][aria-modal="true"]')
      if (open.length && open[open.length - 1] !== dialog.current) return
      if (e.key === 'Escape') onClose()
      if (e.key !== 'Tab' || !dialog.current) return
      // Focus trap: Tab and Shift+Tab cycle inside the dialog.
      const items = [...dialog.current.querySelectorAll(FOCUSABLE)].filter((el) => el.offsetParent !== null)
      if (items.length === 0) {
        e.preventDefault()
        dialog.current.focus({ preventScroll: true })
        return
      }
      const first = items[0]
      const last = items[items.length - 1]
      const active = document.activeElement
      if (e.shiftKey && (active === first || active === dialog.current || !dialog.current.contains(active))) {
        e.preventDefault()
        last.focus()
      } else if (!e.shiftKey && (active === last || !dialog.current.contains(active))) {
        e.preventDefault()
        first.focus()
      }
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  // Portal to <body>: a modal opened inside an animated/glass card would otherwise be
  // trapped in that card's stacking context and painted under later siblings.
  return createPortal(
    <div className={size === 'side' ? 'modal-overlay modal-overlay--side' : 'modal-overlay'} onClick={onClose}>
      <div
        className={size ? `modal modal--${size}` : 'modal'}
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
