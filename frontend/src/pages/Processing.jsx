import { useCallback, useEffect, useRef, useState } from 'react'
import { getAiStatus, getAiSummary } from '../api/ai.js'
import EmptyState from '../components/ui/EmptyState.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import BatchCard, { ItemList } from './processing/BatchCard.jsx'
import usePagedTasks from './processing/usePagedTasks.js'
import ItemPanel from './processing/ItemPanel.jsx'
import StageStrip from './processing/StageStrip.jsx'
import { STAGE_LABEL } from './processing/model.js'
import './Processing.css'

const POLL_RUNNING_MS = 3000
const POLL_IDLE_MS = 30000
const STALE_SECONDS = 600
const BATCH_STEP = 40

// One stage across every batch, newest first: an old failed item is reachable however many batches there are.
function StageList({ stage, refreshKey, onOpenItem }) {
  const paged = usePagedTasks({ stage, enabled: true, refreshKey })
  return (
    <section className="card card--flush stage-list" aria-label={`${STAGE_LABEL[stage]}, all batches`}>
      <ItemList paged={paged} onOpenItem={onOpenItem} empty="Nothing in this stage." />
    </section>
  )
}

export default function Processing() {
  const [summary, setSummary] = useState(null)
  const [status, setStatus] = useState(null)
  const [stage, setStage] = useState(null)
  const [expanded, setExpanded] = useState(() => new Set())
  const [openTask, setOpenTask] = useState(null)
  const [refreshKey, setRefreshKey] = useState(0)
  const [, setBatchCount] = useState(BATCH_STEP)
  const batchCountRef = useRef(BATCH_STEP)
  const [error, setError] = useState('')
  const seeded = useRef(false)
  const inFlight = useRef(null)

  // One load at a time; a newer request aborts the one still in flight.
  const load = useCallback(async () => {
    inFlight.current?.abort()
    const ctl = new AbortController()
    inFlight.current = ctl
    try {
      const [next, st] = await Promise.all([getAiSummary({ batches: batchCountRef.current, signal: ctl.signal }), getAiStatus({ signal: ctl.signal }).catch(() => null)])
      if (ctl.signal.aborted) return
      setSummary(next)
      setStatus(st)
      setRefreshKey((k) => k + 1)
      setError('')
      if (!seeded.current && next.batches.length > 0) {
        seeded.current = true
        setExpanded(new Set([next.batches[0].id])) // the newest or busiest batch opens by itself
      }
    } catch {
      if (!ctl.signal.aborted) setError('Could not load processing status.')
    } finally {
      if (inFlight.current === ctl) inFlight.current = null
    }
  }, [])

  const running = summary ? summary.stages.waiting + summary.stages.reading > 0 : false

  // Poll every 3 s while anything is waiting or being read, every 30 s when idle; never while the tab is hidden.
  useEffect(() => {
    let timer = null
    let stopped = false
    function schedule() {
      clearTimeout(timer)
      if (stopped || document.visibilityState === 'hidden') return
      timer = setTimeout(async () => {
        await load()
        schedule()
      }, running ? POLL_RUNNING_MS : POLL_IDLE_MS)
    }
    function onVisibility() {
      clearTimeout(timer)
      if (document.visibilityState === 'visible') load().then(schedule)
      else inFlight.current?.abort()
    }
    if (summary === null) load().then(schedule)
    else schedule()
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      stopped = true
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [running, summary, load])

  useEffect(() => () => inFlight.current?.abort(), [])

  function toggle(id) {
    setExpanded((set) => {
      const next = new Set(set)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  function openBatch(id) {
    setExpanded((set) => new Set(set).add(id))
  }

  function olderBatches() {
    batchCountRef.current += BATCH_STEP
    setBatchCount(batchCountRef.current)
    load()
  }

  const batches = summary ? summary.batches : []
  const stuck = status && status.oldest_queued_age_seconds > STALE_SECONDS && status.models_healthy === false
  const left = summary ? summary.stages.waiting + summary.stages.reading : 0
  const nowMs = summary ? new Date(summary.now).getTime() : 0

  return (
    <div className="page-container page-container--wide processing">
      <header className="processing__head">
        <h1 className="page-title">Processing</h1>
        {summary && summary.total > 0 && (
          <p className={`processing__live${running ? ' processing__live--on' : ''}`} role="status">
            <span className="processing__pulse" aria-hidden="true" />
            {running ? `${left.toLocaleString('en-IN')} to go` : 'All caught up'}
          </p>
        )}
      </header>

      {stuck && (
        <p className="processing-banner" role="status">
          The local model is not running yet. It may still be downloading. On the server: <code>docker compose ps</code>.
        </p>
      )}

      {error && (
        <p role="alert" className="upload-error">
          {error}
        </p>
      )}
      {summary === null && !error && <Skeleton count={3} height={96} />}

      {summary !== null && summary.total === 0 && (
        <EmptyState title="Nothing sent in yet" hint="SMS, emails and receipts you send in show up here." />
      )}

      {summary !== null && summary.total > 0 && (
        <>
          <StageStrip stages={summary.stages} active={running} selected={stage} onSelect={setStage} />

          {stage && (
            <p className="processing__filter" role="status">
              Showing <strong>{STAGE_LABEL[stage]}</strong> from every batch
              <button type="button" className="link-btn" onClick={() => setStage(null)}>
                Show everything
              </button>
            </p>
          )}

          {stage ? (
            <StageList stage={stage} refreshKey={refreshKey} onOpenItem={setOpenTask} />
          ) : (
            <>
              <ul className="batches">
                {batches.map((b) => (
                  <BatchCard
                    key={b.id}
                    batch={b}
                    nowMs={nowMs}
                    refreshKey={refreshKey}
                    open={expanded.has(b.id)}
                    onToggle={toggle}
                    onOpenItem={setOpenTask}
                    onOpenBatch={openBatch}
                  />
                ))}
              </ul>
              {summary.more_batches > 0 && (
                <div className="processing__older">
                  <p>
                    {summary.more_batches} older {summary.more_batches === 1 ? 'batch is' : 'batches are'} not shown.
                  </p>
                  <button type="button" className="btn btn-secondary" onClick={olderBatches}>
                    Show older batches
                  </button>
                </div>
              )}
            </>
          )}
        </>
      )}

      {openTask && <ItemPanel taskId={openTask} onClose={() => setOpenTask(null)} onChanged={load} />}
    </div>
  )
}
