import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import Modal from '../components/ui/Modal.jsx'
import * as reviewApi from '../api/review.js'
import * as depositsApi from '../api/deposits.js'
import { approveAllStatement } from '../api/statements.js'
import { listAccounts } from '../api/accounts.js'
import { listCategories } from '../api/categories.js'
import { listTags } from '../api/tags.js'
import AutoAddedCard from '../components/review/AutoAddedCard.jsx'
import AutoMergedCard from '../components/review/AutoMergedCard.jsx'
import AssignAccountModal from '../components/review/AssignAccountModal.jsx'
import ModelReadGroups from '../components/review/ModelReadGroups.jsx'
import LockedDocuments from '../components/review/LockedDocuments.jsx'
import ReceiptViewer from '../components/review/ReceiptViewer.jsx'
import ReviewCard from '../components/review/ReviewCard.jsx'
import ReviewRow, { SelectBox, isBulkItem } from '../components/review/ReviewRow.jsx'
import ReviewSection, { WAITING_SECTION, groupLoose, sectionOf } from '../components/review/ReviewSection.jsx'
import PaymentWaiting from '../components/review/PaymentWaiting.jsx'
import { buildGroups } from '../components/review/senderGroups.js'
import StatementGroup from '../components/review/StatementGroup.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import SegmentedControl from '../components/ui/SegmentedControl.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import SwipeActions from '../components/ui/SwipeActions.jsx'
import { addSender } from '../api/accounts.js'
import { useToast } from '../context/ToastContext.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'
import { haptic } from '../utils/haptics.js'
import '../components/review/Review.css'

const ACTIONS = {
  approve: reviewApi.approveTransaction,
  discard: reviewApi.discardTransaction,
  merge: reviewApi.mergeTask,
  dismiss: reviewApi.dismissTask,
  create: reviewApi.createFromTask,
  samePurchase: reviewApi.samePurchase,
  separate: reviewApi.separateTask,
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

const VIEW_KEY = 'paisa.review.view'

function storedView() {
  try {
    return localStorage.getItem(VIEW_KEY) === 'list' ? 'list' : 'grid'
  } catch {
    return 'grid'
  }
}

// A single Dismiss can be taken back only for a text or mail message that found no account (Send to Review);
// a discarded transaction and a receipt have no way back. The server decides for real; this is the warning.
function undoableKind(item) {
  return item.kind === 'unlinked' && (item.source === 'sms' || item.source === 'email')
}

const SECTIONS_KEY = 'paisa.review.sections'

// {section id: false} for the sections the user collapsed; the rest are open. Remembered on this device.
function storedSections() {
  try {
    const parsed = JSON.parse(localStorage.getItem(SECTIONS_KEY) || '{}')
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

const FOCUS_MS = 3000
const ASSIGN_MAX = 500 // the server's limit per assign-many call

// A text or mail that found no account: the only kind "Assign to account" takes (Phase 22.18). An order mail waiting for
// its payment (a receipt-like item, Phase 22.21) takes it too: the owner may book it on an account after all.
function needsAccount(item) {
  return item.kind === 'unlinked' && (item.source === 'sms' || item.source === 'email' || item.reason === 'awaiting_payment')
}

function keyOf(item) {
  return `${item.kind}:${item.id}`
}

export default function Review() {
  const { count, refresh } = useReviewCount()
  const toast = useToast()
  const { user } = useAuth()
  const [view, setViewState] = useState(storedView) // 'grid' | 'list', remembered on this device
  const [searchParams, setSearchParams] = useSearchParams()
  const focusParam = searchParams.get('focus') // "<kind>:<id>": the one item a link wants shown
  const [target, setTarget] = useState(null) // the focus key being brought into view
  const highlightTimer = useRef(null)
  const handledFocus = useRef(null)
  const [readsReady, setReadsReady] = useState(false) // the sender groups are known, so a hidden card can be told
  const [sectionsOpen, setSectionsOpen] = useState(storedSections)
  const [selected, setSelected] = useState(() => new Set()) // keys of ticked cards
  const [confirmBulk, setConfirmBulk] = useState(false)
  const [bulkBusy, setBulkBusy] = useState(false)
  const [assignTarget, setAssignTarget] = useState(null) // { ids, group, title }: the items being assigned to an account
  const [tab, setTab] = useState('pending')
  const [pending, setPending] = useState(null)
  const [autoMerged, setAutoMerged] = useState(null)
  const [autoAdded, setAutoAdded] = useState(null)
  const [modelReads, setModelReads] = useState({ count: 0, ids: [], groups: [] })
  const [everyCard, setEveryCard] = useState(false) // list the card of every model read as well, not just the groups
  const [shownGroup, setShownGroup] = useState(null) // key of the sender group whose cards are the only ones listed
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
  const [rechecking, setRechecking] = useState(false)
  const [lockedKey, setLockedKey] = useState(0) // bumped by pull-to-refresh so the locked list reloads too

  useEffect(() => {
    listAccounts().then(setAccounts).catch(() => {})
    listCategories().then(setCategories).catch(() => {})
    listTags().then(setTags).catch(() => {})
  }, [])

  const loadModelReads = useCallback(() => {
    reviewApi
      .getModelReadGroups()
      .then(setModelReads)
      .catch(() => {})
      .finally(() => setReadsReady(true))
  }, [])

  const loadPending = useCallback(async () => {
    try {
      setPending(await reviewApi.listPending())
      loadModelReads()
      setLoadError('')
    } catch (err) {
      setLoadError(err.response?.data?.detail || 'Could not load the review queue.')
    }
  }, [loadModelReads])

  const loadAutoMerged = useCallback(async () => {
    try {
      setAutoMerged(await reviewApi.listAutoMerged(30))
      setLoadError('')
    } catch (err) {
      setLoadError(err.response?.data?.detail || 'Could not load auto-merged receipts.')
    }
  }, [])

  const loadAutoAdded = useCallback(async () => {
    try {
      setAutoAdded(await reviewApi.listAutoAdded(30))
      setLoadError('')
    } catch (err) {
      setLoadError(err.response?.data?.detail || 'Could not load what was added automatically.')
    }
  }, [])

  const loadTab = useCallback(
    () => (tab === 'pending' ? loadPending() : tab === 'auto' ? loadAutoMerged() : loadAutoAdded()),
    [tab, loadPending, loadAutoMerged, loadAutoAdded],
  )

  useEffect(() => {
    loadTab()
  }, [loadTab])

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
      if (opts.offerLink) {
        // Never added silently: one click on the toast links the sender, then the waiting items are checked again.
        const { taskId, accountId, accountName, kind, label } = opts.offerLink
        toast.withAction(`Always use ${accountName || 'this account'} for ${kind === 'sms' ? 'texts' : 'mail'} from ${label}?`, {
          label: 'Always use',
          onClick: async () => {
            try {
              await addSender(accountId, taskId)
              await reviewApi.recheckReview()
              toast.success(`Linked ${label} to ${accountName || 'the account'}`)
              refresh()
              loadPending()
            } catch (err) {
              toast.fromError(err, 'Could not link that sender.')
            }
          },
        })
      } else {
        toast.success(opts.message || 'Review updated')
      }
      loadModelReads()
      refresh()
    },
    [pending, refresh, toast, loadModelReads, loadPending],
  )

  // "One purchase" / "Separate" (Phase 22.27): the server groups the waiting items again, so the list is loaded again.
  const regroup = useCallback(
    async (fn, message) => {
      try {
        await fn(ACTIONS)
      } catch (err) {
        toast.fromError(err, 'Action failed.')
        if (err.response?.status === 409) loadPending()
        throw err
      }
      toast.success(message)
      await Promise.all([loadPending(), refresh()])
    },
    [toast, loadPending, refresh],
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

  // "Show all" of a group lists only its cards; the rest of the queue comes back with "Show everything".
  const shownIds = useMemo(() => {
    const group = modelReads.groups.find((g) => g.key === shownGroup)
    return group ? new Set(group.ids) : null
  }, [modelReads, shownGroup])
  // The reads inside a group have no card of their own until asked for: hundreds of them would bury the rest.
  const groupedIds = useMemo(() => new Set(modelReads.ids), [modelReads])

  // Rows created by a statement import are shown as one group per import; everything else as before.
  const { groups, loose } = useMemo(() => {
    const byImport = new Map()
    const rest = []
    for (const item of pending || []) {
      if (shownIds && !(item.kind === 'transaction' && shownIds.has(item.id))) continue
      if (!shownIds && !everyCard && item.kind === 'transaction' && groupedIds.has(item.id)) continue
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
  }, [pending, shownIds, groupedIds, everyCard])

  const sections = useMemo(() => groupLoose(loose), [loose])
  // Every section starts open except "Waiting for their payment": nothing there needs the owner yet (Phase 22.21).
  const isOpen = useCallback((id) => (id === WAITING_SECTION ? sectionsOpen[id] === true : sectionsOpen[id] !== false), [sectionsOpen])

  const setSectionOpen = useCallback((id, open) => {
    setSectionsOpen((prev) => {
      if ((id === WAITING_SECTION ? prev[id] === true : prev[id] !== false) === open) return prev
      const next = { ...prev, [id]: open }
      try {
        localStorage.setItem(SECTIONS_KEY, JSON.stringify(next))
      } catch {
        // storage blocked: the choice lasts for this visit only
      }
      return next
    })
  }, [])

  // ?focus=<kind>:<id>: make that item visible (clear a sender filter, open its section), then the effect below
  // scrolls to it. An item that is not waiting any more says so.
  useEffect(() => {
    if (!focusParam) handledFocus.current = null
    if (!focusParam || pending === null || !readsReady || tab !== 'pending' || handledFocus.current === focusParam) return
    handledFocus.current = focusParam
    const item = pending.find((i) => keyOf(i) === focusParam)
    if (!item) {
      toast.info('That item is no longer waiting in Review.')
    } else {
      // The "Show all" of a sender group hides every other card, not only other transactions.
      const inShown = item.kind === 'transaction' && shownIds?.has(item.id)
      if (shownIds && !inShown) setShownGroup(null)
      // A model read inside a sender group has no card until every card is listed (also after leaving another group).
      if (!inShown && item.kind === 'transaction' && groupedIds.has(item.id)) setEveryCard(true)
      setSectionOpen(sectionOf(item), true)
      setTarget(focusParam)
    }
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        next.delete('focus')
        return next
      },
      { replace: true },
    )
  }, [focusParam, pending, readsReady, tab, shownIds, groupedIds, toast, setSearchParams, setSectionOpen])

  // Scroll to the target once it is on screen (a closed group or section needs a render first), mark it for about
  // 3 s and move keyboard focus to it. Gives up after about two seconds.
  useEffect(() => {
    if (!target) return undefined
    let tries = 0
    let timer
    const find = () => {
      const el = [...document.querySelectorAll('[data-review-key]')].find((e) => e.dataset.reviewKey === target)
      if (!el) {
        if (++tries < 40) timer = setTimeout(find, 50)
        else setTarget(null)
        return
      }
      const calm = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
      el.scrollIntoView({ block: 'center', behavior: calm ? 'auto' : 'smooth' })
      el.focus({ preventScroll: true })
      el.classList.add('review-focus')
      clearTimeout(highlightTimer.current)
      highlightTimer.current = setTimeout(() => el.classList.remove('review-focus'), FOCUS_MS)
      setTarget(null)
    }
    find()
    return () => clearTimeout(timer)
  }, [target])

  useEffect(() => () => clearTimeout(highlightTimer.current), [])

  // Approve one sender's plain pending model reads (or all of them): one request, the server decides which.
  const approveModelReads = useCallback(async (group) => {
    try {
      const { approved } = await reviewApi.approveModelReads(group ? group.ids : modelReads.ids, group ? group.key : null)
      haptic()
      toast.success(`${approved} approved`)
    } catch (err) {
      if (err.response?.status === 409) loadPending() // the list moved on: show the new one
      throw err
    }
    setShownGroup(null)
    await Promise.all([loadPending(), refresh()])
  }, [modelReads, loadPending, refresh, toast])


  const undoAdded = useCallback(
    async (item) => {
      if (item.kind === 'wallet_pair') {
        await reviewApi.undoDuplicate(item.evidence_id)
        setAutoAdded((list) => list.filter((i) => i.evidence_id !== item.evidence_id))
        toast.success('Merge undone. The two stay separate.')
        refresh()
        return
      }
      await reviewApi.undoAutoAdded(item.transaction.id)
      setAutoAdded((list) => list.filter((i) => i.transaction.id !== item.transaction.id))
      toast.success('Sent back to Review. That sender is no longer trusted.')
      refresh()
    },
    [refresh, toast],
  )

  const undo = useCallback(
    async (item) => {
      await reviewApi.unmergeTask(item.task_id)
      setAutoMerged((list) => list.filter((i) => i.task_id !== item.task_id))
      toast.success('Merge undone')
      refresh()
    },
    [refresh, toast],
  )

  const refreshCurrent = useCallback(() => Promise.all([loadTab(), refresh()]), [loadTab, refresh])
  const pullRefresh = useCallback(() => {
    setLockedKey((k) => k + 1)
    return refreshCurrent()
  }, [refreshCurrent])

  const recheck = useCallback(async () => {
    setRechecking(true)
    try {
      const { matched } = await reviewApi.recheckReview()
      toast.success(`${matched} ${matched === 1 ? 'item' : 'items'} matched`)
      await refreshCurrent()
    } catch (err) {
      toast.fromError(err, 'Could not check Review again.')
    } finally {
      setRechecking(false)
    }
  }, [refreshCurrent, toast])

  const openViewer = useCallback((taskId, transaction) => setViewer({ taskId, transaction }), [])

  const setView = useCallback((next) => {
    setViewState(next)
    try {
      localStorage.setItem(VIEW_KEY, next)
    } catch {
      // storage blocked: the choice lasts for this visit only
    }
  }, [])

  const toggleSelected = useCallback((item) => {
    setSelected((prev) => {
      const next = new Set(prev)
      const key = keyOf(item)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }, [])

  // What a bulk dismiss may act on: ticked cards that are still in the list on screen (never a hidden one).
  const shownItems = useMemo(() => [...groups.flatMap((g) => g.items), ...loose], [groups, loose])
  const selectedItems = useMemo(() => shownItems.filter((i) => isBulkItem(i) && selected.has(keyOf(i))), [shownItems, selected])
  // "Select all shown": the plain cards in the list. The rows inside a statement group stay behind its own header.
  const selectable = useMemo(() => loose.filter(isBulkItem), [loose])
  const allShownSelected = selectable.length > 0 && selectable.every((i) => selected.has(keyOf(i)))

  // "Select all" of one section: its bulk-dismissable items, ticked or (when all are) cleared.
  function selectSection(section) {
    const items = section.items.filter(isBulkItem)
    const all = items.every((i) => selected.has(keyOf(i)))
    setSelected((prev) => {
      const next = new Set(prev)
      for (const i of items) {
        if (all) next.delete(keyOf(i))
        else next.add(keyOf(i))
      }
      return next
    })
  }

  function selectAllShown() {
    setSelected((prev) => {
      const next = new Set(prev)
      for (const i of selectable) {
        if (allShownSelected) next.delete(keyOf(i))
        else next.add(keyOf(i))
      }
      return next
    })
  }

  // Phase 22.18: texts and mails that wait for an account, and the sender groups they make.
  const selectedNeedsAccount = useMemo(() => selectedItems.filter(needsAccount), [selectedItems])
  const waitingGroups = useMemo(() => buildGroups((pending || []).filter((i) => needsAccount(i) && i.reason !== 'awaiting_payment')), [pending])
  // Phase 22.21: order mails that wait for their payment, by sender (their own section, closed until opened).
  const paymentGroups = useMemo(() => buildGroups((pending || []).filter((i) => i.reason === 'awaiting_payment')), [pending])
  const [confirmDismissGroup, setConfirmDismissGroup] = useState(null)

  // Phase 22.19: possible matches with ONE candidate and no splits can be merged together; a tie needs a choice.
  const mergeable = useMemo(
    () => (pending || []).filter((i) => i.kind === 'potential_match' && i.transaction && !i.parsed?.merge?.tie && !i.parsed?.merge?.has_splits && !['date_disagrees', 'same_purchase'].includes(i.parsed?.merge?.why_code) && !(i.group && !i.group.sure)),
    [pending],
  )
  const [confirmMergeAll, setConfirmMergeAll] = useState(false)

  async function mergeAll() {
    setBulkBusy(true)
    try {
      const ids = mergeable.map((i) => i.task_id)
      const result = { merged: 0, skipped: 0, failed: [] }
      for (let start = 0; start < ids.length; start += ASSIGN_MAX) {
        const part = await reviewApi.mergeMany(ids.slice(start, start + ASSIGN_MAX))
        result.merged += part.merged
        result.skipped += part.skipped
        result.failed.push(...part.failed)
      }
      setConfirmMergeAll(false)
      haptic()
      const parts = [`${result.merged} merged`]
      if (result.skipped > 0) parts.push(`${result.skipped} skipped`)
      if (result.failed.length > 0) parts.push(`${result.failed.length} failed`)
      const message = parts.join(' · ')
      if (result.failed.length > 0) toast.error(`${message}: ${[...new Set(result.failed.map((f) => f.reason))].join('; ')}`)
      else toast.success(message)
      await Promise.all([loadPending(), refresh()])
    } catch (err) {
      setConfirmMergeAll(false)
      toast.fromError(err, 'Could not merge these.')
      loadPending()
    } finally {
      setBulkBusy(false)
    }
  }

  async function assignToAccount(accountId, alwaysUse = false) {
    const { ids, group } = assignTarget
    setBulkBusy(true)
    try {
      // The server takes at most 500 at a time: a big sender group (months of imported mail) goes in turns.
      const result = { booked: 0, flagged: 0, failed: [], booked_ids: [], account_name: '', linked: false, linked_booked: 0 }
      for (let start = 0; start < ids.length; start += ASSIGN_MAX) {
        const part = await reviewApi.assignMany(accountId, ids.slice(start, start + ASSIGN_MAX), group, alwaysUse)
        result.booked += part.booked
        result.flagged += part.flagged
        result.failed.push(...part.failed)
        result.booked_ids.push(...part.booked_ids)
        result.account_name = part.account_name
        result.linked = result.linked || part.linked_sender
        result.linked_booked += part.linked_booked
      }
      setAssignTarget(null)
      const done = new Set(result.booked_ids)
      setSelected((prev) => new Set([...prev].filter((k) => !done.has(k.split(':')[1]))))
      haptic()
      const parts = [`${result.booked} booked to ${result.account_name}`]
      if (result.linked) parts.push(`mail from ${assignTarget.linkLabel} now goes to ${result.account_name}${result.linked_booked > 0 ? ` (${result.linked_booked} more booked)` : ''}`)
      if (result.flagged > 0) parts.push(`${result.flagged} may be duplicates`)
      if (result.failed.length > 0) parts.push(`${result.failed.length} failed`)
      const message = parts.join(' · ')
      if (result.flagged > 0) {
        toast.withAction(message, {
          label: 'See duplicates',
          onClick: () => {
            setSectionOpen('possible_duplicate', true)
            setTimeout(() => document.querySelector('.review-section[aria-label="Duplicates"]')?.scrollIntoView({ block: 'start' }), 100)
          },
        })
      } else if (result.failed.length > 0) {
        toast.error(`${message}: ${[...new Set(result.failed.map((f) => f.reason))].join('; ')}`)
      } else {
        toast.success(message)
      }
      await Promise.all([loadPending(), refresh()])
    } catch (err) {
      setAssignTarget(null)
      toast.fromError(err, 'Could not assign these.')
      loadPending()
    } finally {
      setBulkBusy(false)
    }
  }

  const cannotUndo = useMemo(() => {
    const discards = selectedItems.filter((i) => i.kind === 'transaction').length
    const receipts = selectedItems.filter((i) => i.kind !== 'transaction' && !undoableKind(i)).length
    return { discards, receipts }
  }, [selectedItems])

  const undoBatch = useCallback(
    async (items) => {
      try {
        const { restored, skipped } = await reviewApi.undismissMany(items.map(({ kind, id }) => ({ kind, id })))
        toast.success(
          skipped.length
            ? `${restored.length} restored, ${skipped.length} could not be`
            : `${restored.length} ${restored.length === 1 ? 'item' : 'items'} restored`,
        )
      } catch (err) {
        toast.fromError(err, 'Could not undo.')
      }
      await Promise.all([loadPending(), refresh()])
    },
    [toast, loadPending, refresh],
  )

  // Dismiss every order mail of one sender that waits for its payment (confirmed first; the server dismisses what it can).
  async function dismissGroup(group) {
    setBulkBusy(true)
    try {
      const { dismissed, skipped } = await reviewApi.dismissMany(group.ids.map((id) => ({ kind: 'unlinked', id })))
      const gone = new Set(dismissed.map((d) => `${d.kind}:${d.id}`))
      setPending((list) => (list || []).filter((i) => !gone.has(keyOf(i))))
      setConfirmDismissGroup(null)
      haptic()
      toast.success(`${dismissed.length} dismissed${skipped.length ? `, ${skipped.length} skipped` : ''}`)
      refresh()
    } catch (err) {
      setConfirmDismissGroup(null)
      toast.fromError(err, 'Could not dismiss these.')
      loadPending()
    } finally {
      setBulkBusy(false)
    }
  }

  async function dismissSelected() {
    const batch = selectedItems
    setBulkBusy(true)
    try {
      const { dismissed, skipped } = await reviewApi.dismissMany(batch.map(({ kind, id }) => ({ kind, id })))
      const gone = new Set(dismissed.map((d) => `${d.kind}:${d.id}`))
      setPending((list) => (list || []).filter((i) => !gone.has(keyOf(i))))
      setSelected((prev) => new Set([...prev].filter((k) => !gone.has(k))))
      setConfirmBulk(false)
      haptic()
      const undoable = dismissed.filter((d) => d.undoable)
      const note = skipped.length ? ` ${skipped.length} skipped: ${[...new Set(skipped.map((x) => x.reason))].join('; ')}.` : ''
      const message = `${dismissed.length} dismissed.${note}`
      if (undoable.length) {
        toast.withAction(message, { label: 'Undo', onClick: () => undoBatch(undoable) })
      } else if (skipped.length) {
        toast.error(message)
      } else {
        toast.success(message)
      }
      loadModelReads()
      refresh()
    } catch (err) {
      setConfirmBulk(false)
      toast.fromError(err, 'Could not dismiss these.')
      loadPending()
    } finally {
      setBulkBusy(false)
    }
  }

  // One review card; a transaction card can be swiped (right approves, left discards). In the list view the card
  // opens inside its row; either way the card and its actions are the same component.
  function renderItem(item) {
    const card = (
      <ReviewCard
        item={item}
        accounts={accounts}
        categories={categories}
        tags={tags}
        error={errors[keyOf(item)]}
        onAct={act}
        onRegroup={regroup}
        onViewReceipt={openViewer}
        onModeChange={(open) => setFormOpen((f) => (Boolean(f[keyOf(item)]) === open ? f : { ...f, [keyOf(item)]: open }))}
        onDirtyChange={(isDirty) => setDirty((d) => (Boolean(d[keyOf(item)]) === isDirty ? d : { ...d, [keyOf(item)]: isDirty }))}
      />
    )
    // Swipe right approves, left discards (AI transactions only;
    // the card's own buttons stay as the non-gesture path).
    const body =
      item.kind !== 'transaction' ? (
        card
      ) : (
        <SwipeActions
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
    const isSelected = selected.has(keyOf(item))
    if (view === 'list') {
      return (
        <ReviewRow
          key={keyOf(item)}
          item={item}
          currency={item.currency || user?.default_currency || 'INR'}
          selected={isSelected}
          onToggle={toggleSelected}
          reveal={target === keyOf(item)}
        >
          {body}
        </ReviewRow>
      )
    }
    return (
      <div key={keyOf(item)} className={`review-cell${isSelected ? ' review-cell--selected' : ''}`} data-review-key={keyOf(item)} tabIndex={-1}>
        <SelectBox item={item} selected={isSelected} onToggle={toggleSelected} />
        {body}
      </div>
    )
  }

  return (
    <div className="page-container page-container--wide">
      <h1 className="page-title">Review</h1>

      <PullToRefresh onRefresh={pullRefresh}>
      <LockedDocuments reloadKey={lockedKey} onChanged={refreshCurrent} />
      <SegmentedControl
        kind="tab"
        label="Review queue"
        className="review-tabs"
        options={[
          { value: 'pending', label: `Pending${count > 0 ? ` (${count})` : ''}` },
          { value: 'auto', label: 'Auto-merged' },
          { value: 'added', label: 'Added automatically' },
        ]}
        value={tab}
        onChange={setTab}
      />

      {loadError && <div className="form-error">{loadError}</div>}

      {tab === 'pending' && (
        <>
          <ModelReadGroups
            groups={modelReads.groups}
            shown={shownGroup}
            onShow={setShownGroup}
            onApprove={approveModelReads}
            everyCard={everyCard}
            onEveryCard={setEveryCard}
            waiting={waitingGroups}
            onAssign={(group) => setAssignTarget({ ids: group.ids, group: group.key, title: `Assign ${group.count} from ${group.label}`, linkLabel: group.kind === 'mail' ? group.label : null })}
          />
          {pending && pending.some((i) => i.kind === 'unlinked') && (
            <div className="review-recheck">
              <p className="review-recheck__hint">
                Items with no account are matched again when you add an account number. Check again to match receipts and order mails with their payments.
              </p>
              <button type="button" className="btn btn-secondary" disabled={rechecking} onClick={recheck}>
                {rechecking ? 'Checking...' : 'Check Review again'}
              </button>
            </div>
          )}
          {pending === null && !loadError && <Skeleton count={3} height={120} />}
          {pending && pending.length === 0 && (
            <EmptyState title="All caught up" hint="Nothing is waiting for your review." />
          )}
          {pending && pending.length > 0 && (
            <div className="review-toolbar">
              <SegmentedControl
                kind="radio"
                label="Review layout"
                className="review-toolbar__view"
                options={[
                  { value: 'grid', label: 'Grid' },
                  { value: 'list', label: 'List' },
                ]}
                value={view}
                onChange={setView}
              />
              {selectable.length > 0 && (
                <label className="review-toolbar__all">
                  <input type="checkbox" checked={allShownSelected} onChange={selectAllShown} />
                  <span>Select all shown ({selectable.length})</span>
                </label>
              )}
            </div>
          )}
          {selectedItems.length > 0 && (
            <div className="review-bulkbar glass" role="region" aria-label="Selected items">
              <span className="review-bulkbar__count">{selectedItems.length} selected</span>
              {selectedNeedsAccount.length > 0 && (
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={bulkBusy}
                  onClick={() =>
                    setAssignTarget({
                      ids: selectedNeedsAccount.map((i) => i.id),
                      group: null,
                      title: `Assign ${selectedNeedsAccount.length} to an account`,
                    })
                  }
                >
                  Assign to account…
                </button>
              )}
              <button type="button" className="btn btn-danger" disabled={bulkBusy} onClick={() => setConfirmBulk(true)}>
                Dismiss
              </button>
              <button type="button" className="btn btn-secondary" disabled={bulkBusy} onClick={() => setSelected(new Set())}>
                Clear
              </button>
            </div>
          )}
          {pending && pending.length > 0 && groups.length > 0 && (
            <div className={`review-list review-list--${view}`}>
              {groups.map((group) => (
                <StatementGroup
                  key={group.id}
                  group={group}
                  unsaved={group.items.filter((i) => dirty[keyOf(i)]).length}
                  onApproveAll={approveStatement}
                  revealIndex={target ? group.items.findIndex((i) => keyOf(i) === target) : null}
                >
                  {group.items.map((item) => renderItem(item))}
                </StatementGroup>
              ))}
            </div>
          )}
          {pending &&
            sections.map((section) => {
              const bulk = section.items.filter(isBulkItem)
              return (
                <ReviewSection
                  key={section.id}
                  section={section}
                  open={isOpen(section.id)}
                  onToggle={(id) => setSectionOpen(id, !isOpen(id))}
                  bulkCount={bulk.length}
                  allSelected={bulk.length > 0 && bulk.every((i) => selected.has(keyOf(i)))}
                  onSelectAll={selectSection}
                  view={view}
                  headExtra={
                    section.id === 'potential_match' && mergeable.length > 0 ? (
                      <button type="button" className="btn btn-secondary btn-sm review-section__merge-all" disabled={bulkBusy} onClick={() => setConfirmMergeAll(true)}>
                        Merge all with one candidate ({mergeable.length})
                      </button>
                    ) : null
                  }
                >
                  {section.id === WAITING_SECTION && (
                    <PaymentWaiting
                      groups={paymentGroups}
                      busy={bulkBusy}
                      onAssign={(group) =>
                        setAssignTarget({ ids: group.ids, group: group.key, title: `Book ${group.count} from ${group.label}`, linkLabel: group.kind === 'mail' ? group.label : null })
                      }
                      onDismiss={setConfirmDismissGroup}
                    />
                  )}
                  {section.items.map((item) => renderItem(item))}
                </ReviewSection>
              )
            })}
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

      {tab === 'added' && (
        <>
          {autoAdded === null && !loadError && <Skeleton count={3} height={140} />}
          {autoAdded && autoAdded.length === 0 && (
            <EmptyState
              title="Nothing added automatically"
              hint="Messages from senders you have trusted, added in the last 30 days, appear here so you can check them."
            />
          )}
          {autoAdded && autoAdded.length > 0 && (
            <div className="review-list">
              {autoAdded.map((item) => (
                <AutoAddedCard key={item.evidence_id || item.transaction.id} item={item} onUndo={undoAdded} onViewReceipt={openViewer} />
              ))}
            </div>
          )}
        </>
      )}

      </PullToRefresh>

      {confirmMergeAll && (
        <Modal title="Merge all with one candidate?" onClose={() => !bulkBusy && setConfirmMergeAll(false)}>
          <p>
            {mergeable.length} possible match{mergeable.length === 1 ? '' : 'es'} will merge, each receipt into the one
            transaction it fits. Matches with more than one candidate, or whose date disagrees with the payment, are left for you. Each merge can be undone.
          </p>
          <div style={{ display: 'flex', gap: 'var(--space-3)', marginTop: 'var(--space-4)' }}>
            <button type="button" className="btn btn-secondary btn-block" disabled={bulkBusy} onClick={() => setConfirmMergeAll(false)}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary btn-block" disabled={bulkBusy} onClick={mergeAll}>
              {bulkBusy ? 'Merging…' : `Merge ${mergeable.length}`}
            </button>
          </div>
        </Modal>
      )}

      {confirmDiscard && (
        <Modal title="Discard transaction?" onClose={() => setConfirmDiscard(null)}>
          <p>
            Discard &quot;{confirmDiscard.description || 'this transaction'}&quot;? It will not count towards your spending.
          </p>
          <div style={{ display: 'flex', gap: 'var(--space-3)', marginTop: 'var(--space-4)' }}>
            <button type="button" className="btn btn-secondary btn-block" onClick={() => setConfirmDiscard(null)}>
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

      {confirmBulk && (
        <Modal title={`Dismiss ${selectedItems.length} ${selectedItems.length === 1 ? 'item' : 'items'}?`} onClose={() => (bulkBusy ? null : setConfirmBulk(false))}>
          {cannotUndo.discards + cannotUndo.receipts === 0 ? (
            <p>You can undo right after.</p>
          ) : (
            <>
              <p>
                You can undo right after, except for{' '}
                {[
                  cannotUndo.discards > 0 && `${cannotUndo.discards} discarded ${cannotUndo.discards === 1 ? 'transaction' : 'transactions'}`,
                  cannotUndo.receipts > 0 && `${cannotUndo.receipts} ${cannotUndo.receipts === 1 ? 'receipt or document' : 'receipts or documents'}`,
                ]
                  .filter(Boolean)
                  .join(' and ')}
                . Those cannot be brought back.
              </p>
              {cannotUndo.discards > 0 && <p>A discarded transaction no longer counts towards your spending.</p>}
            </>
          )}
          <div style={{ display: 'flex', gap: 'var(--space-3)', marginTop: 'var(--space-4)' }}>
            <button type="button" className="btn btn-secondary btn-block" disabled={bulkBusy} onClick={() => setConfirmBulk(false)}>
              Cancel
            </button>
            <button type="button" className="btn btn-danger btn-block" disabled={bulkBusy} onClick={dismissSelected}>
              {bulkBusy ? 'Dismissing…' : 'Dismiss'}
            </button>
          </div>
        </Modal>
      )}

      {confirmDismissGroup && (
        <Modal title={`Dismiss ${confirmDismissGroup.count} ${confirmDismissGroup.count === 1 ? 'order' : 'orders'}?`} onClose={() => (bulkBusy ? null : setConfirmDismissGroup(null))}>
          <p>These order mails from {confirmDismissGroup.label} will not join a payment. This cannot be undone.</p>
          <div style={{ display: 'flex', gap: 'var(--space-3)', marginTop: 'var(--space-4)' }}>
            <button type="button" className="btn btn-secondary btn-block" disabled={bulkBusy} onClick={() => setConfirmDismissGroup(null)}>
              Cancel
            </button>
            <button type="button" className="btn btn-danger btn-block" disabled={bulkBusy} onClick={() => dismissGroup(confirmDismissGroup)}>
              {bulkBusy ? 'Dismissing…' : 'Dismiss'}
            </button>
          </div>
        </Modal>
      )}

      {assignTarget && (
        <AssignAccountModal
          title={assignTarget.title}
          count={assignTarget.ids.length}
          accounts={accounts}
          busy={bulkBusy}
          linkLabel={assignTarget.linkLabel || null}
          onConfirm={assignToAccount}
          onClose={() => setAssignTarget(null)}
        />
      )}

      {viewer && (
        <ReceiptViewer taskId={viewer.taskId} transaction={viewer.transaction} onClose={() => setViewer(null)} />
      )}
    </div>
  )
}
