import { useEffect, useRef, useState } from 'react'

// A count that eases to its new value instead of jumping. With reduced motion it jumps, as it always did.
export default function useAnimatedNumber(target, ms = 600) {
  const [shown, setShown] = useState(target)
  const from = useRef(target)
  useEffect(() => {
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
    if (reduced || from.current === target) {
      from.current = target
      setShown(target)
      return undefined
    }
    const start = performance.now()
    const begin = from.current
    let frame = 0
    function tick(now) {
      const t = Math.min((now - start) / ms, 1)
      const eased = 1 - (1 - t) ** 3
      const value = Math.round(begin + (target - begin) * eased)
      from.current = value
      setShown(value)
      if (t < 1) frame = requestAnimationFrame(tick)
    }
    frame = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(frame)
  }, [target, ms])
  return shown
}
