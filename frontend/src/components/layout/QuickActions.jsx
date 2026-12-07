import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import SmsPasteModal from './SmsPasteModal.jsx'
import './Shell.css'

// The app-wide floating "+" menu: Add transaction, Upload receipt, Paste SMS.
export default function QuickActions() {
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

  return (
    <>
      <div className="quick-actions">
        {open && (
          <>
            <button type="button" className="quick-actions__scrim" aria-label="Close menu" onClick={() => setOpen(false)} />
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
        <button
          type="button"
          className="quick-actions__toggle"
          aria-label="Quick actions"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
        >
          +
        </button>
      </div>
      {smsOpen && <SmsPasteModal onClose={() => setSmsOpen(false)} />}
    </>
  )
}
