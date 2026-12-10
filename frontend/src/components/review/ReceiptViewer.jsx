import { useCallback, useEffect, useRef, useState } from 'react'
import { getAiTask } from '../../api/ai.js'
import { fetchReceiptBlob } from '../../api/review.js'
import { formatMoney } from '../../utils/money.js'
import Skeleton from '../ui/Skeleton.jsx'

const MIN_SCALE = 1
const MAX_SCALE = 6

function clamp(value, lo, hi) {
  return Math.min(hi, Math.max(lo, value))
}

function toCents(value) {
  return Math.round((Number(value) || 0) * 100)
}

// Hand-rolled zoom (buttons, wheel, two-pointer pinch) and pan (one pointer).
function ZoomableImage({ src, alt }) {
  const [view, setView] = useState({ scale: 1, x: 0, y: 0 })
  const box = useRef(null)
  const pointers = useRef(new Map())
  const gesture = useRef(null)

  const zoomTo = useCallback((factor) => {
    setView((v) => {
      const scale = clamp(v.scale * factor, MIN_SCALE, MAX_SCALE)
      return scale === MIN_SCALE ? { scale, x: 0, y: 0 } : { ...v, scale }
    })
  }, [])

  useEffect(() => {
    const el = box.current
    if (!el) return undefined
    function onWheel(e) {
      e.preventDefault()
      zoomTo(e.deltaY < 0 ? 1.15 : 1 / 1.15)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [zoomTo])

  function distance() {
    const [a, b] = [...pointers.current.values()]
    return Math.hypot(a.x - b.x, a.y - b.y)
  }

  function onPointerDown(e) {
    e.currentTarget.setPointerCapture?.(e.pointerId)
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
    gesture.current = pointers.current.size === 2 ? { pinch: distance() } : { x: e.clientX, y: e.clientY }
  }

  function onPointerMove(e) {
    if (!pointers.current.has(e.pointerId)) return
    pointers.current.set(e.pointerId, { x: e.clientX, y: e.clientY })
    const g = gesture.current
    if (!g) return
    if (pointers.current.size === 2 && g.pinch) {
      const next = distance()
      zoomTo(next / g.pinch)
      gesture.current = { pinch: next }
    } else if (pointers.current.size === 1 && g.x !== undefined) {
      const dx = e.clientX - g.x
      const dy = e.clientY - g.y
      gesture.current = { x: e.clientX, y: e.clientY }
      setView((v) => (v.scale > MIN_SCALE ? { ...v, x: v.x + dx, y: v.y + dy } : v))
    }
  }

  function onPointerUp(e) {
    pointers.current.delete(e.pointerId)
    gesture.current = null
    const [rest] = [...pointers.current.values()]
    if (rest) gesture.current = { x: rest.x, y: rest.y }
  }

  return (
    <div
      ref={box}
      className="receipt-viewer__file"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={onPointerUp}
    >
      <img
        className="receipt-viewer__img"
        src={src}
        alt={alt}
        draggable={false}
        style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }}
      />
      <div className="receipt-viewer__zoom">
        <button type="button" className="btn btn-secondary" onClick={() => zoomTo(1.25)} aria-label="Zoom in">
          +
        </button>
        <button type="button" className="btn btn-secondary" onClick={() => zoomTo(1 / 1.25)} aria-label="Zoom out">
          −
        </button>
        <button type="button" className="btn btn-secondary" onClick={() => setView({ scale: 1, x: 0, y: 0 })}>
          Reset
        </button>
      </div>
    </div>
  )
}

// transaction: the matched / created transaction summary (or null), for the
// total-discrepancy highlight.
export default function ReceiptViewer({ taskId, transaction, onClose }) {
  const [url, setUrl] = useState(null)
  const [mime, setMime] = useState('')
  const [parsed, setParsed] = useState(null)
  const [error, setError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    let objectUrl = null
    fetchReceiptBlob(taskId, { signal: controller.signal })
      .then((blob) => {
        objectUrl = URL.createObjectURL(blob)
        setMime(blob.type || '')
        setUrl(objectUrl)
      })
      .catch((err) => {
        if (controller.signal.aborted) return
        setError(err.response?.status === 404 ? 'Receipt file not found.' : 'Could not load the receipt.')
      })
    getAiTask(taskId, { signal: controller.signal })
      .then((task) => setParsed(task.parsed_result || {}))
      .catch(() => {})
    return () => {
      controller.abort()
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [taskId])

  useEffect(() => {
    function onKeyDown(e) {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const isPdf = mime === 'application/pdf'
  const currency = parsed?.currency || transaction?.currency || 'INR'
  const receiptTotal = parsed?.total_amount
  const mismatch =
    transaction && receiptTotal != null && toCents(receiptTotal) !== toCents(transaction.total_amount)

  return (
    <div className="receipt-viewer" role="dialog" aria-modal="true" aria-label="Receipt">
      <div className="receipt-viewer__bar">
        <strong>Receipt</strong>
        <button type="button" className="btn btn-secondary" onClick={onClose}>
          Close
        </button>
      </div>
      <div className="receipt-viewer__body">
        {error && <div className="receipt-viewer__file form-error">{error}</div>}
        {!error && !url && (
          <div className="receipt-viewer__file">
            <Skeleton count={1} height={200} />
          </div>
        )}
        {url && isPdf && (
          <div className="receipt-viewer__file">
            <iframe className="receipt-viewer__frame" src={url} title="Receipt PDF" />
          </div>
        )}
        {url && !isPdf && <ZoomableImage src={url} alt="Receipt" />}

        <div className="receipt-viewer__side glass">
          {!parsed && <Skeleton count={3} height={20} />}
          {parsed && (
            <>
              <div className="receipt-viewer__row">
                <span>Store</span>
                <span>{parsed.store_name || '—'}</span>
              </div>
              <div className="receipt-viewer__row">
                <span>Date</span>
                <span>{parsed.date || parsed.date_assumed || '—'}</span>
              </div>
              <div className="receipt-viewer__row">
                <span>Receipt total</span>
                <span>{receiptTotal != null ? formatMoney(receiptTotal, currency) : '—'}</span>
              </div>
              {transaction && (
                <div className="receipt-viewer__row">
                  <span>Transaction total</span>
                  <span>{formatMoney(transaction.total_amount, transaction.currency)}</span>
                </div>
              )}
              {mismatch && (
                <div className="receipt-viewer__discrepancy" role="alert">
                  Receipt total does not match the transaction total.
                </div>
              )}
              {parsed.tax != null && (
                <div className="receipt-viewer__row">
                  <span>Tax</span>
                  <span>{formatMoney(parsed.tax, currency)}</span>
                </div>
              )}
              {(parsed.items || []).map((item, index) => (
                <div key={index} className="receipt-viewer__row">
                  <span>{item.description}</span>
                  <span>{formatMoney(item.amount, currency)}</span>
                </div>
              ))}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
