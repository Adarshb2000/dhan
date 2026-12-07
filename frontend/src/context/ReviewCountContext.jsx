import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { getReviewCount } from '../api/review.js'

const ReviewCountContext = createContext({ count: 0, pulse: false, refresh: () => {} })

// Pending-review badge: fetched on mount (app load), on window focus, and
// whenever a review action calls refresh().
export function ReviewCountProvider({ children }) {
  const [count, setCount] = useState(0)
  const [pulse, setPulse] = useState(false)
  const previous = useRef(null) // null until the first fetch: no pulse on load

  const refresh = useCallback(async () => {
    try {
      const next = await getReviewCount()
      if (previous.current !== null && next > previous.current) setPulse(true)
      previous.current = next
      setCount(next)
    } catch {
      // badge is best-effort
    }
  }, [])

  useEffect(() => {
    refresh()
    window.addEventListener('focus', refresh)
    return () => window.removeEventListener('focus', refresh)
  }, [refresh])

  useEffect(() => {
    if (!pulse) return undefined
    const timer = setTimeout(() => setPulse(false), 1400)
    return () => clearTimeout(timer)
  }, [pulse])

  const value = useMemo(() => ({ count, pulse, refresh }), [count, pulse, refresh])
  return <ReviewCountContext.Provider value={value}>{children}</ReviewCountContext.Provider>
}

export function useReviewCount() {
  return useContext(ReviewCountContext)
}
