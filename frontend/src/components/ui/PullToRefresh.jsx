import { useEffect, useRef, useState } from 'react'
import './PullToRefresh.css'

const THRESHOLD = 64
const MAX_PULL = 96

function scrollTopOf() {
  return window.scrollY || document.documentElement.scrollTop || 0
}

// Touch pull-to-refresh. Engages only at scrollTop === 0 and only on a
// downward drag. touchmove is registered NON-passive so preventDefault can
// stop the browser's native vertical pan from taking the gesture over (which
// would fire pointercancel and kill it); preventDefault is called only while
// actually pulling, so normal scrolling is untouched. (Swipe rows use pointer
// events separately and are unaffected.)
export default function PullToRefresh({ onRefresh, children }) {
  const [pull, setPull] = useState(0)
  const [refreshing, setRefreshing] = useState(false)
  const rootRef = useRef(null)
  const refreshRef = useRef(onRefresh)
  const busyRef = useRef(false)

  useEffect(() => {
    refreshRef.current = onRefresh
  }, [onRefresh])

  useEffect(() => {
    const el = rootRef.current
    if (!el) return undefined
    let startY = null
    let startX = 0
    let decided = false
    let pulling = false
    let current = 0

    function reset() {
      startY = null
      pulling = false
      current = 0
      setPull(0)
    }

    function onTouchStart(e) {
      if (busyRef.current || e.touches.length !== 1) return
      startY = scrollTopOf() === 0 ? e.touches[0].clientY : null
      startX = e.touches[0].clientX
      decided = false
      pulling = false
    }

    function onTouchMove(e) {
      if (startY == null) return
      if (scrollTopOf() > 0) {
        reset()
        return
      }
      const dy = e.touches[0].clientY - startY
      const dx = e.touches[0].clientX - startX
      if (!decided) {
        if (dx === 0 && dy === 0) return
        // Direction lock on the first movement: engage only for a mostly
        // vertical, downward drag; otherwise ignore the whole gesture.
        decided = true
        if (!(Math.abs(dy) > Math.abs(dx) && dy > 0)) {
          startY = null
          return
        }
      }
      if (dy <= 0) {
        current = 0
        setPull(0)
        return
      }
      pulling = true
      if (e.cancelable) e.preventDefault()
      current = Math.min(dy * 0.5, MAX_PULL)
      setPull(current)
    }

    async function onTouchEnd() {
      if (startY == null) return
      const committed = pulling && current >= THRESHOLD
      reset()
      if (!committed) return
      busyRef.current = true
      setRefreshing(true)
      try {
        await refreshRef.current()
      } finally {
        busyRef.current = false
        setRefreshing(false)
      }
    }

    el.addEventListener('touchstart', onTouchStart, { passive: true })
    el.addEventListener('touchmove', onTouchMove, { passive: false })
    el.addEventListener('touchend', onTouchEnd)
    el.addEventListener('touchcancel', reset)
    return () => {
      el.removeEventListener('touchstart', onTouchStart)
      el.removeEventListener('touchmove', onTouchMove)
      el.removeEventListener('touchend', onTouchEnd)
      el.removeEventListener('touchcancel', reset)
    }
  }, [])

  const visible = refreshing ? THRESHOLD : pull
  return (
    <div className="ptr" ref={rootRef}>
      <div
        className={`ptr__indicator${refreshing ? ' ptr__indicator--spin' : ''}`}
        style={{ height: visible, opacity: Math.min(visible / THRESHOLD, 1) }}
        aria-hidden={!refreshing && pull === 0}
        role="status"
      >
        <span className="ptr__icon">{refreshing ? '↻' : pull >= THRESHOLD ? '↑' : '↓'}</span>
      </div>
      {children}
    </div>
  )
}
