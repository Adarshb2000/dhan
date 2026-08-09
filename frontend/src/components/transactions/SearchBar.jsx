import { useEffect, useState } from 'react'

export default function SearchBar({ value, onChange, delay = 300 }) {
  const [draft, setDraft] = useState(value)

  useEffect(() => {
    const timer = setTimeout(() => {
      if (draft !== value) onChange(draft)
    }, delay)
    return () => clearTimeout(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft, delay])

  return (
    <div className="search-bar">
      <span className="search-bar__icon" aria-hidden="true">
        ⌕
      </span>
      <input
        type="search"
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        placeholder="Search transactions…"
        aria-label="Search transactions"
      />
    </div>
  )
}
