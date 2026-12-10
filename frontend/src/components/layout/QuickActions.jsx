import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import SmsPasteModal from './SmsPasteModal.jsx'
import './Shell.css'

// The app-wide floating "+" menu: Add transaction, Upload receipt, Paste SMS.
// `variant` picks where it lives: the floating button on phones, or the "New" button in the sidebar on desktop.
// CSS shows exactly one of them at a time.
export default function QuickActions({ variant = 'fab' }) {
  const [open, setOpen] = useState(false)
  const [smsOpen, setSmsOpen] = useState(false)
  const { pathname, key } = useLocation()

  // Close on any navigation, including same-path ones like /transactions?new=1.
  useEffect(() => {
    setOpen(false)
  }, [key])

  useEffect(() => {
    if (!open) return undefined
    const onKey = (e) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open])

  if (pathname === '/upload') return null

  // Sidebar: the button leads and the menu unfolds below it. Floating button: the menu stacks above it. Either
  // way the DOM order is the visual order, so Tab follows what you see.
  const toggle = (
    <button
      type="button"
      className="quick-actions__toggle"
      aria-label="Quick actions"
      aria-expanded={open}
      onClick={() => setOpen((v) => !v)}
    >
      <span className="quick-actions__plus" aria-hidden="true">
        +
      </span>
      <span className="quick-actions__label">New</span>
    </button>
  )

  return (
    <>
      <div className={`quick-actions quick-actions--${variant}`}>
        {open && <button type="button" className="quick-actions__scrim" aria-label="Close menu" onClick={() => setOpen(false)} />}
        {variant === 'sidebar' && toggle}
        {open && (
          <>
            <Link to="/transactions?new=1" className="quick-actions__item">
              Add transaction
            </Link>
            <Link to="/upload" className="quick-actions__item">
              Upload receipt
            </Link>
            <button
              type="button"
              className="quick-actions__item"
              onClick={() => {
                setOpen(false)
                setSmsOpen(true)
              }}
            >
              Paste SMS
            </button>
          </>
        )}
        {variant !== 'sidebar' && toggle}
      </div>
      {smsOpen && <SmsPasteModal onClose={() => setSmsOpen(false)} />}
    </>
  )
}
