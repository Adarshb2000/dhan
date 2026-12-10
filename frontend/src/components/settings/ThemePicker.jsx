import { useEffect, useId, useRef, useState } from 'react'
import { THEMES } from '../../context/ThemeContext.jsx'

// Light and dark halves of one theme, drawn from the --sw-* values in styles/tokens/swatches.css.
function Swatch({ id }) {
  return (
    <span className="theme-swatch" data-theme={id} aria-hidden="true">
      <span className="theme-swatch__half theme-swatch__half--light">
        <i className="theme-swatch__ink" />
        <i className="theme-swatch__dot" />
      </span>
      <span className="theme-swatch__half theme-swatch__half--dark">
        <i className="theme-swatch__ink" />
        <i className="theme-swatch__dot" />
      </span>
    </span>
  )
}

// A dropdown of the themes, each with a swatch. (A native <select> cannot show swatches.)
// Keyboard: Enter / Space / Down open it; Up / Down / Home / End move; Enter / Space choose; Escape / Tab close.
export default function ThemePicker({ value, onChange, labelledBy }) {
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(0)
  const root = useRef(null)
  const button = useRef(null)
  const list = useRef(null)
  const uid = useId()
  const current = THEMES.find((t) => t.id === value) || THEMES[0]

  useEffect(() => {
    if (!open) return undefined
    list.current?.focus()
    const onDown = (e) => {
      if (root.current && !root.current.contains(e.target)) setOpen(false)
    }
    document.addEventListener('pointerdown', onDown)
    return () => document.removeEventListener('pointerdown', onDown)
  }, [open])

  function openList() {
    setActive(Math.max(0, THEMES.findIndex((t) => t.id === value)))
    setOpen(true)
  }

  function choose(i) {
    setOpen(false)
    button.current?.focus()
    if (THEMES[i].id !== value) onChange(THEMES[i].id)
  }

  function onButtonKey(e) {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault()
      openList()
    }
  }

  function onListKey(e) {
    const last = THEMES.length - 1
    if (e.key === 'ArrowDown') setActive((a) => Math.min(last, a + 1))
    else if (e.key === 'ArrowUp') setActive((a) => Math.max(0, a - 1))
    else if (e.key === 'Home') setActive(0)
    else if (e.key === 'End') setActive(last)
    else if (e.key === 'Enter' || e.key === ' ') choose(active)
    else if (e.key === 'Escape') {
      setOpen(false)
      button.current?.focus()
    } else if (e.key === 'Tab') setOpen(false)
    else return
    if (e.key !== 'Tab') e.preventDefault()
  }

  return (
    <div className="theme-picker" ref={root}>
      <button
        ref={button}
        type="button"
        className="theme-picker__button"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-labelledby={labelledBy}
        onClick={() => (open ? setOpen(false) : openList())}
        onKeyDown={onButtonKey}
      >
        <Swatch id={current.id} />
        <span className="theme-picker__text">
          <span className="theme-picker__name">{current.label}</span>
          <span className="theme-picker__hint">{current.hint}</span>
        </span>
        <span className="theme-picker__chevron" aria-hidden="true">
          ▾
        </span>
      </button>
      {open && (
        <ul
          ref={list}
          className="theme-picker__list glass-strong"
          role="listbox"
          tabIndex={-1}
          aria-labelledby={labelledBy}
          aria-activedescendant={`${uid}-${THEMES[active].id}`}
          onKeyDown={onListKey}
        >
          {THEMES.map((t, i) => (
            <li
              key={t.id}
              id={`${uid}-${t.id}`}
              role="option"
              aria-selected={t.id === value}
              className={`theme-picker__option${i === active ? ' theme-picker__option--active' : ''}`}
              onPointerEnter={() => setActive(i)}
              onClick={() => choose(i)}
            >
              <Swatch id={t.id} />
              <span className="theme-picker__text">
                <span className="theme-picker__name">{t.label}</span>
                <span className="theme-picker__hint">{t.hint}</span>
              </span>
              {t.id === value && (
                <span className="theme-picker__check" aria-hidden="true">
                  ✓
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
