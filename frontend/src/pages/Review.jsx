import { useCallback, useEffect, useMemo, useState } from 'react'
import Modal from '../components/ui/Modal.jsx'
import * as reviewApi from '../api/review.js'
import * as depositsApi from '../api/deposits.js'
import { approveAllStatement } from '../api/statements.js'
import { listAccounts } from '../api/accounts.js'
import { listCategories } from '../api/categories.js'
import { listTags } from '../api/tags.js'
import AutoMergedCard from '../components/review/AutoMergedCard.jsx'
import LockedDocuments from '../components/review/LockedDocuments.jsx'
import ReceiptViewer from '../components/review/ReceiptViewer.jsx'
import ReviewCard from '../components/review/ReviewCard.jsx'
import StatementGroup from '../components/review/StatementGroup.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import SwipeActions from '../components/ui/SwipeActions.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'
import { haptic } from '../utils/haptics.js'
import '../components/review/Review.css'

const ACTIONS = {
  approve: reviewApi.approveTransaction,
  discard: reviewApi.discardTransaction,
  merge: reviewApi.mergeTask,
  dismiss: reviewApi.dismissTask,
  create: reviewApi.createFromTask,
  duplicateSame: reviewApi.duplicateSame,
  duplicateDifferent: reviewApi.duplicateDifferent,
  duplicateNotAPurchase: reviewApi.duplicateNotAPurchase,
  transferPair: reviewApi.transferPair,
  transferNotATransfer: reviewApi.transferNotATransfer,
  transferToCard: reviewApi.transferToCard,
  depositConfirm: depositsApi.confirmDeposit,
  depositFund: depositsApi.fundDeposit,
  depositDismiss: depositsApi.dismissDeposit,
  depositClosure: depositsApi.answerClosure,
  depositApplyRenewal: depositsApi.applyRenewal,
}

function keyOf(item) {
  return `${item.kind}:${item.id}`
}

export default function Review() {
  const { count, refresh } = useReviewCount()
  const toast = useToast()
  const [tab, setTab] = useState('pending')
  const [pending, setPending] = useState(null)
  const [autoMerged, setAutoMerged] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [accounts, setAccounts] = useState([])
  const [categories, setCategories] = useState([])
  const [tags, setTags] = useState([])
  const [viewer, setViewer] = useState(null)
  const [formOpen, setFormOpen] = useState({}) // item key -> edit/create form open (swipe disabled)
  const [confirmDiscard, setConfirmDiscard] = useState(null)
  const [dirty, setDirty] = useState({}) // item key -> its edit form holds unsaved changes
  // Errors live here (not in the card) so they survive an optimistic removal that rolls back.
  const [errors, setErrors] = useState({})
  const [lockedKey, setLockedKey] = useState(0) // bumped by pull-to-refresh so the locked list reloads too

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
        toast.fromError(err, 'Action failed.')
        throw err
      }
      if (!opts.optimistic) setPending((list) => list.filter((i) => keyOf(i) !== keyOf(item)))
      if (opts.haptic) haptic()
      toast.success(opts.message || 'Review updated')
      refresh()
    },
    [pending, refresh, toast],
  )

  // Approve every pending row of one statement import: one request, the server decides which rows.
  const approveStatement = useCallback(
    async (group) => {
      try {
        const { approved } = await approveAllStatement(group.id)
        setPending((list) => list.filter((i) => i.statement_import_id !== group.id))
        haptic()
        toast.success(`${approved} approved`)
        refresh()
      } catch (err) {
        toast.fromError(err, 'Could not approve this statement.')
        throw err
      }
    },
    [refresh, toast],
  )

  // Rows created by a statement import are shown as one group per import; everything else as before.
  const { groups, loose } = useMemo(() => {
    const byImport = new Map()
    const rest = []
    for (const item of pending || []) {
      if (item.kind === 'transaction' && item.statement_import_id) {
        if (!byImport.has(item.statement_import_id)) {
          byImport.set(item.statement_import_id, {
            id: item.statement_import_id,
            label: item.statement_label || 'Bank statement',
            items: [],
          })
        }
        byImport.get(item.statement_import_id).items.push(item)
      } else {
        rest.push(item)
      }
    }
    return { groups: [...byImport.values()], loose: rest }
  }, [pending])

  const undo = useCallback(
    async (item) => {
      await reviewApi.unmergeTask(item.task_id)
      setAutoMerged((list) => list.filter((i) => i.task_id !== item.task_id))
      toast.success('Merge undone')
      refresh()
    },
    [refresh, toast],
  )

  const refreshCurrent = useCallback(
    () => Promise.all([tab === 'pending' ? loadPending() : loadAutoMerged(), refresh()]),
    [tab, loadPending, loadAutoMerged, refresh],
  )
  const pullRefresh = useCallback(() => {
    setLockedKey((k) => k + 1)
    return refreshCurrent()
  }, [refreshCurrent])

  const openViewer = useCallback((taskId, transaction) => setViewer({ taskId, transaction }), [])

  // One review card; a transaction card can be swiped (right approves, left discards).
  function renderItem(item) {
    const card = (
      <ReviewCard
        item={item}
        accounts={accounts}
        categories={categories}
        tags={tags}
        error={errors[keyOf(item)]}
        onAct={act}
        onViewReceipt={openViewer}
        onModeChange={(open) => setFormOpen((f) => (Boolean(f[keyOf(item)]) === open ? f : { ...f, [keyOf(item)]: open }))}
        onDirtyChange={(isDirty) => setDirty((d) => (Boolean(d[keyOf(item)]) === isDirty ? d : { ...d, [keyOf(item)]: isDirty }))}
      />
    )
    // Swipe right approves, left discards (AI transactions only;
    // the card's own buttons stay as the non-gesture path).
    if (item.kind !== 'transaction') return <div key={keyOf(item)}>{card}</div>
    return (
      <SwipeActions
        key={keyOf(item)}
        fallback={false}
        disabled={Boolean(formOpen[keyOf(item)])}
        editLabel="Approve"
        deleteLabel="Discard"
        onEdit={() => act(item, (api) => api.approve(item.id), { optimistic: true, haptic: true }).catch(() => {})}
        onDelete={() => setConfirmDiscard(item)}
      >
        {card}
      </SwipeActions>
    )
  }

  return (
    <div className="page-container">
      <h1 className="section-title">Review</h1>

      <PullToRefresh onRefresh={pullRefresh}>
      <LockedDocuments reloadKey={lockedKey} onChanged={refreshCurrent} />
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
              {groups.map((group) => (
                <StatementGroup
                  key={group.id}
                  group={group}
                  unsaved={group.items.filter((i) => dirty[keyOf(i)]).length}
                  onApproveAll={approveStatement}
                >
                  {group.items.map((item) => renderItem(item))}
                </StatementGroup>
              ))}
              {loose.map((item) => renderItem(item))}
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

      </PullToRefresh>

      {confirmDiscard && (
        <Modal title="Discard transaction?" onClose={() => setConfirmDiscard(null)}>
          <p>
            Discard &quot;{confirmDiscard.description || 'this transaction'}&quot;? It will not count towards your spending.
          </p>
          <div style={{ display: 'flex', gap: 'var(--space-3)', marginTop: 'var(--space-4)' }}>
            <button type="button" className="btn btn-ghost btn-block" onClick={() => setConfirmDiscard(null)}>
              Cancel
            </button>
            <button
              type="button"
              className="btn btn-primary btn-block"
              onClick={() => {
                const target = confirmDiscard
                setConfirmDiscard(null)
                act(target, (api) => api.discard(target.id), { optimistic: true }).catch(() => {})
              }}
            >
              Discard
            </button>
          </div>
        </Modal>
      )}

      {viewer && (
        <ReceiptViewer taskId={viewer.taskId} transaction={viewer.transaction} onClose={() => setViewer(null)} />
      )}
    </div>
  )
}
