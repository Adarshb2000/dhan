import { useEffect, useRef, useState } from 'react'
import { formatMoney } from '../../utils/money.js'
import { prefersReducedMotion } from '../../utils/pwa.js'

const DURATION = 700

// Count-up display of a money figure. Display only: the target comes from the
// API as a string and is never summed here. Reduced motion jumps straight to
// the value.
export default function AnimatedNumber({ value, currency }) {
  const target = Number(value) || 0
  const [shown, setShown] = useState(() => (prefersReducedMotion() ? target : 0))
  const fromRef = useRef(shown)

  useEffect(() => {
    if (prefersReducedMotion()) {
      setShown(target)
      fromRef.current = target
      return undefined
    }
    const from = fromRef.current
    const start = performance.now()
    let frame
    function tick(now) {
      const t = Math.min((now - start) / DURATION, 1)
      const eased = 1 - (1 - t) ** 3
      const current = from + (target - from) * eased
      fromRef.current = current
      setShown(current)
      if (t < 1) frame = requestAnimationFrame(tick)
    }
    frame = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(frame)
  }, [target])

  return (
    <span aria-label={formatMoney(target, currency)}>
      <span aria-hidden="true">{formatMoney(shown, currency)}</span>
    </span>
  )
}
