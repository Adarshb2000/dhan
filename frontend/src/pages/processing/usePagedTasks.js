import { useCallback, useEffect, useRef, useState } from 'react'
import { listAiTasks } from '../../api/ai.js'

export const PAGE = 25
const MAX_RELOAD = 200 // the server's page limit

// Pages of tasks for one filter (a batch, a stage, or both), newest first. It reloads the pages already shown when
// refreshKey changes, never lets two loads race (each reload aborts the one before it and a stale answer is ignored),
// skips a reload while "show more" is in flight, and keeps rows loaded past the first 200.
export default function usePagedTasks({ batch, stage, enabled, refreshKey }) {
  const [items, setItems] = useState(null)
  const [more, setMore] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const itemsRef = useRef(null)
  const loading = useRef(false)
  const reloadCtl = useRef(null)
  const moreCtl = useRef(null)
  const filter = `${batch || ''}|${stage || ''}`

  function put(list) {
    itemsRef.current = list
    setItems(list)
  }

  // A new filter starts over.
  useEffect(() => {
    reloadCtl.current?.abort()
    moreCtl.current?.abort()
    loading.current = false
    setBusy(false)
    put(null)
    setMore(false)
  }, [filter])

  useEffect(
    () => () => {
      reloadCtl.current?.abort()
      moreCtl.current?.abort()
    },
    [],
  )

  const reload = useCallback(async () => {
    if (loading.current) return
    reloadCtl.current?.abort()
    const ctl = new AbortController()
    reloadCtl.current = ctl
    const have = itemsRef.current
    const limit = Math.min(Math.max(have ? have.length : 0, PAGE), MAX_RELOAD)
    try {
      const page = await listAiTasks({ batch, stage, limit, signal: ctl.signal })
      if (ctl.signal.aborted || loading.current) return
      // rows past the first 200 stay as they were; the head is the fresh page
      const tail = have && have.length > limit ? have.slice(limit) : []
      put([...page, ...tail])
      setMore(tail.length > 0 || page.length === limit)
      setError('')
    } catch {
      if (!ctl.signal.aborted) setError('Could not load these items.')
    }
  }, [batch, stage])

  useEffect(() => {
    if (enabled) reload()
  }, [enabled, reload, refreshKey])

  async function loadMore() {
    const list = itemsRef.current
    if (!list || list.length === 0 || loading.current) return
    reloadCtl.current?.abort() // a reload that is still out would overwrite the longer list
    const ctl = new AbortController()
    moreCtl.current = ctl
    loading.current = true
    setBusy(true)
    const last = list[list.length - 1]
    try {
      const page = await listAiTasks({ batch, stage, limit: PAGE, cursor: `${last.created_at},${last.id}`, signal: ctl.signal })
      if (ctl.signal.aborted) return
      put([...list, ...page])
      setMore(page.length === PAGE)
    } catch {
      if (!ctl.signal.aborted) setError('Could not load more.')
    } finally {
      if (moreCtl.current === ctl) {
        loading.current = false
        setBusy(false)
      }
    }
  }

  return { items, more, busy, error, loadMore }
}
