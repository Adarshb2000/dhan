import { useCallback, useEffect, useState } from 'react'
import * as reviewApi from '../api/review.js'
import { listAccounts } from '../api/accounts.js'
import { listCategories } from '../api/categories.js'
import { listTags } from '../api/tags.js'
import AutoMergedCard from '../components/review/AutoMergedCard.jsx'
import ReceiptViewer from '../components/review/ReceiptViewer.jsx'
import ReviewCard from '../components/review/ReviewCard.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'
import { haptic } from '../utils/haptics.js'
import '../components/review/Review.css'

const ACTIONS = {
  approve: reviewApi.approveTransaction,
  discard: reviewApi.discardTransaction,
  merge: reviewApi.mergeTask,
  dismiss: reviewApi.dismissTask,
  create: reviewApi.createFromTask,
}

function keyOf(item) {
  return `${item.kind}:${item.id}`
}

export default function Review() {
  const { count, refresh } = useReviewCount()
  const [tab, setTab] = useState('pending')
  const [pending, setPending] = useState(null)
  const [autoMerged, setAutoMerged] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [accounts, setAccounts] = useState([])
  const [categories, setCategories] = useState([])
  const [tags, setTags] = useState([])
  const [viewer, setViewer] = useState(null)
  // Errors live here (not in the card) so they survive an optimistic removal that rolls back.
  const [errors, setErrors] = useState({})

  useEffect(() => {
    listAccounts().then(setAccounts).catch(() => {})
    listCategories().then(setCategories).catch(() => {})
    listTags().then(setTags).catch(() => {})
  }, [])

  const loadPending = useCallback(async () => {
    try {
      setPending(await reviewApi.listPending())
      setLoadError('')
    } catch (err) {
      setLoadError(err.response?.data?.detail || 'Could not load the review queue.')
    }
  }, [])

  const loadAutoMerged = useCallback(async () => {
    try {
      setAutoMerged(await reviewApi.listAutoMerged(30))
      setLoadError('')
    } catch (err) {
      setLoadError(err.response?.data?.detail || 'Could not load auto-merged receipts.')
    }
  }, [])

  useEffect(() => {
    if (tab === 'pending') loadPending()
    else loadAutoMerged()
  }, [tab, loadPending, loadAutoMerged])

  // Runs one review action. opts.optimistic removes the card first and puts it
  // back (rethrowing) if the server refuses. After success the badge refreshes.
  const act = useCallback(
    async (item, fn, opts = {}) => {
      const index = (pending || []).findIndex((i) => keyOf(i) === keyOf(item))
      const key = keyOf(item)
      setErrors((e) => ({ ...e, [key]: '' }))
      if (opts.optimistic) setPending((list) => list.filter((i) => keyOf(i) !== keyOf(item)))
      try {
        await fn(ACTIONS)
      } catch (err) {
        if (opts.optimistic) {
          // Put back only this item; other cards' concurrent changes stay.
          setPending((list) =>
            list.some((i) => keyOf(i) === keyOf(item))
              ? list
              : [...list.slice(0, Math.max(index, 0)), item, ...list.slice(Math.max(index, 0))],
          )
        }
        setErrors((e) => ({ ...e, [key]: err.response?.data?.detail || 'Action failed.' }))
        throw err
      }
      if (!opts.optimistic) setPending((list) => list.filter((i) => keyOf(i) !== keyOf(item)))
      if (opts.haptic) haptic()
      refresh()
    },
    [pending, refresh],
  )

  const undo = useCallback(
    async (item) => {
      await reviewApi.unmergeTask(item.task_id)
      setAutoMerged((list) => list.filter((i) => i.task_id !== item.task_id))
      refresh()
    },
    [refresh],
  )

  const openViewer = useCallback((taskId, transaction) => setViewer({ taskId, transaction }), [])

  return (
    <div className="page-container">
      <h1 className="section-title">Review</h1>

      <div className="review-tabs" role="tablist">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'pending'}
          className={`review-tabs__tab${tab === 'pending' ? ' review-tabs__tab--active' : ''}`}
          onClick={() => setTab('pending')}
        >
          Pending{count > 0 ? ` (${count})` : ''}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'auto'}
          className={`review-tabs__tab${tab === 'auto' ? ' review-tabs__tab--active' : ''}`}
          onClick={() => setTab('auto')}
        >
          Auto-merged
        </button>
      </div>

      {loadError && <div className="form-error">{loadError}</div>}

      {tab === 'pending' && (
        <>
          {pending === null && !loadError && <Skeleton count={3} height={120} />}
          {pending && pending.length === 0 && (
            <EmptyState title="All caught up" hint="Nothing is waiting for your review." />
          )}
          {pending && pending.length > 0 && (
            <div className="review-list">
              {pending.map((item) => (
                <ReviewCard
                  key={keyOf(item)}
                  item={item}
                  accounts={accounts}
                  categories={categories}
                  tags={tags}
                  error={errors[keyOf(item)]}
                  onAct={act}
                  onViewReceipt={openViewer}
                />
              ))}
            </div>
          )}
        </>
      )}

      {tab === 'auto' && (
        <>
          {autoMerged === null && !loadError && <Skeleton count={3} height={140} />}
          {autoMerged && autoMerged.length === 0 && (
            <EmptyState title="No auto-merged receipts" hint="Receipts merged automatically in the last 30 days appear here." />
          )}
          {autoMerged && autoMerged.length > 0 && (
            <div className="review-list">
              {autoMerged.map((item) => (
                <AutoMergedCard key={item.task_id} item={item} onUndo={undo} onViewReceipt={openViewer} />
              ))}
            </div>
          )}
        </>
      )}

      {viewer && (
        <ReceiptViewer taskId={viewer.taskId} transaction={viewer.transaction} onClose={() => setViewer(null)} />
      )}
    </div>
  )
}
