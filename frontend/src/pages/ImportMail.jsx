import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { cancelMailImport, IMPORT_MAX_BYTES, listMailImports, sendMailImportFiles, startMailImport } from '../api/mail.js'
import { useToast } from '../context/ToastContext.jsx'
import { formatWhen } from '../mail/format.js'
import '../components/mail/Inbox.css'
import '../components/upload/Upload.css'

const POLL_MS = 5000
const MAX_EML = 500
const ACTIVE = ['queued', 'running']
const STATUS_TEXT = {
  uploading: 'Upload not finished',
  queued: 'Waiting to start',
  running: 'Importing',
  done: 'Done',
  failed: 'Failed',
  cancelled: 'Cancelled',
}

export function isActive(imp) {
  return ACTIVE.includes(imp.status)
}

function detail(err, fallback) {
  if (err.response?.status === 413) return 'The files are too large for the server or proxy.'
  const d = err.response?.data?.detail
  return typeof d === 'string' ? d : fallback
}

// Checks the chosen files before sending: one .mbox, or up to 500 .eml files. Returns an error text or ''.
export function checkFiles(files) {
  if (files.length === 0) return ''
  if (files.reduce((sum, f) => sum + f.size, 0) > IMPORT_MAX_BYTES) return 'The files add up to more than 500 MB. Export fewer mails.'
  const names = files.map((f) => f.name.toLowerCase())
  if (files.length === 1 && names[0].endsWith('.mbox')) return ''
  if (names.every((n) => n.endsWith('.eml'))) {
    return files.length > MAX_EML ? `Choose up to ${MAX_EML} .eml files at a time.` : ''
  }
  return 'Choose one .mbox file, or up to 500 .eml files.'
}

function Counters({ imp }) {
  const reasons = Object.entries(imp.skipped_reasons || {})
  return (
    <>
      <p className="import-counts">
        <span>{imp.stored} stored</span>
        <span>{imp.duplicate} already here</span>
        <span>{imp.skipped} skipped</span>
        {imp.total > 0 && <span>of {imp.total}</span>}
      </p>
      {reasons.length > 0 && (
        <ul className="import-reasons">
          {reasons.map(([reason, n]) => (
            <li key={reason}>
              {n} skipped: {reason}
            </li>
          ))}
        </ul>
      )}
    </>
  )
}

export default function ImportMail() {
  const toast = useToast()
  const [imports, setImports] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [files, setFiles] = useState([])
  const [progress, setProgress] = useState(null)
  const [error, setError] = useState('')
  const [cancelling, setCancelling] = useState(null)
  const [confirmResume, setConfirmResume] = useState(null)
  const inFlight = useRef(null)
  const input = useRef(null)

  // One load at a time; a newer request aborts the one still in flight.
  const load = useCallback(async (signal) => {
    inFlight.current?.abort()
    const ctl = new AbortController()
    inFlight.current = ctl
    const onAbort = () => ctl.abort()
    signal?.addEventListener('abort', onAbort)
    try {
      const list = await listMailImports({ signal: ctl.signal })
      if (ctl.signal.aborted) return
      setImports(list)
      setLoadError('')
    } catch {
      if (!ctl.signal.aborted) setLoadError('Could not load your imports.')
    } finally {
      signal?.removeEventListener('abort', onAbort)
      if (inFlight.current === ctl) inFlight.current = null
    }
  }, [])

  useEffect(() => {
    load()
    return () => inFlight.current?.abort()
  }, [load])

  const working = imports ? imports.some(isActive) : false

  // Poll every 5 s while an import is waiting or running; never while the tab is hidden.
  useEffect(() => {
    if (!working) return undefined
    const ctl = new AbortController()
    let timer = null
    function schedule() {
      clearTimeout(timer)
      if (ctl.signal.aborted || document.visibilityState === 'hidden') return
      timer = setTimeout(async () => {
        await load(ctl.signal)
        schedule()
      }, POLL_MS)
    }
    function onVisibility() {
      if (ctl.signal.aborted) return
      clearTimeout(timer)
      if (document.visibilityState === 'visible') {
        load(ctl.signal).then(schedule)
      } else {
        inFlight.current?.abort()
      }
    }
    schedule()
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      ctl.abort()
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [working, load])

  function pick(e) {
    const chosen = Array.from(e.target.files || [])
    setFiles(chosen)
    setError(checkFiles(chosen))
  }

  // The unfinished upload of exactly these files, if there is one.
  function unfinishedFor(chosen) {
    const sizes = chosen.map((f) => f.size)
    return (imports || []).find(
      (i) => i.status === 'uploading' && i.file_sizes.length === sizes.length && i.file_sizes.every((s, n) => s === sizes[n]),
    )
  }

  function send() {
    setError('')
    const open = unfinishedFor(files)
    if (open) setConfirmResume(open) // ask first: carry on, or start over
    else go(null)
  }

  async function go(open) {
    setConfirmResume(null)
    setError('')
    setProgress(0)
    try {
      const made = open || (await startMailImport(files))
      await sendMailImportFiles({ id: made.id, files, have: made.uploaded_bytes, onProgress: setProgress })
      setFiles([])
      if (input.current) input.current.value = ''
      await load()
    } catch (err) {
      setError(detail(err, 'Could not upload the files. Choose them again to carry on where it stopped.'))
      await load()
    } finally {
      setProgress(null)
    }
  }

  async function startOver(open) {
    setConfirmResume(null)
    try {
      await cancelMailImport(open.id)
    } catch (err) {
      toast.fromError(err, 'Could not cancel the unfinished upload.')
      await load()
      return
    }
    await go(null)
  }

  async function cancel(id) {
    setCancelling(id)
    try {
      const next = await cancelMailImport(id)
      setImports((list) => list.map((i) => (i.id === id ? next : i)))
    } catch (err) {
      toast.fromError(err, 'Could not cancel the import.')
      load()
    } finally {
      setCancelling(null)
    }
  }

  const uploading = progress !== null
  const unfinished = imports ? imports.some((i) => i.status === 'uploading') : false
  const blocked = working || uploading
  const problem = checkFiles(files)

  return (
    <div className="page-container">
      <div className="inbox-header">
        <h1 className="section-title">Import old mail</h1>
        <Link to="/inbox" className="btn btn-ghost">
          Inbox
        </Link>
      </div>

      <div className="glass inbox-card">
        <h2 className="inbox-card__title">Gmail</h2>
        <ol>
          <li>In Gmail, make a label, for example "Bank alerts".</li>
          <li>
            Search for the bank and card mails, for example{' '}
            <code>from:(alerts@hdfcbank.net OR alerts@icicibank.com)</code>, select them all and apply the label.
          </li>
          <li>
            Open{' '}
            <a href="https://takeout.google.com" target="_blank" rel="noopener noreferrer">
              takeout.google.com
            </a>
            . Choose Deselect all, then tick Mail.
          </li>
          <li>
            Under Mail choose "All Mail data included", untick "Include all messages in Mail", and tick only your label.
          </li>
          <li>
            Create the export. Google emails you a link to the archive (a <code>.zip</code> or <code>.tgz</code> file).
            Download and unzip it. The file is <code>Takeout/Mail/&lt;label&gt;.mbox</code>.
          </li>
          <li>Choose that file below.</li>
        </ol>
      </div>

      <div className="glass inbox-card">
        <h2 className="inbox-card__title">Outlook</h2>
        <ol>
          <li>
            Outlook for Mac and the new Outlook for Windows: select the mails and drag them to a folder on your
            computer, or use File, then Save as. Each one becomes an <code>.eml</code> file.
          </li>
          <li>
            Classic Outlook for Windows saves <code>.msg</code> files, which paisa cannot read. Use Outlook on the web
            instead: open the message, choose the <code>...</code> menu, then Download, then "Download as EML". Repeat
            for each message.
          </li>
          <li>Choose up to 500 of the <code>.eml</code> files below.</li>
        </ol>
      </div>

      <div className="glass inbox-card">
        <h2 className="inbox-card__title">Choose the files</h2>
        <input
          ref={input}
          type="file"
          multiple
          accept=".mbox,.eml"
          onChange={pick}
          disabled={blocked}
          aria-label="Mail export files"
        />
        {files.length > 0 && !problem && (
          <p>{files.length === 1 ? files[0].name : `${files.length} files chosen`}</p>
        )}
        <div className="inbox-actions">
          <button type="button" className="btn btn-primary" onClick={send} disabled={blocked || files.length === 0 || !!problem || !!confirmResume}>
            {uploading ? 'Uploading...' : 'Start import'}
          </button>
        </div>
        {working && !uploading && <p>An import is already running. You can start another when it ends.</p>}
        {confirmResume && (
          <div role="alert" className="inbox-note">
            <p>
              Carrying on the unfinished upload of {confirmResume.file_sizes.length} file
              {confirmResume.file_sizes.length === 1 ? '' : 's'} (
              {(confirmResume.file_sizes.reduce((a, b) => a + b, 0) / (1024 * 1024)).toFixed(1)} MB).
            </p>
            <div className="inbox-actions">
              <button type="button" className="btn btn-primary" onClick={() => go(confirmResume)}>
                Continue
              </button>
              <button type="button" className="btn btn-ghost" onClick={() => startOver(confirmResume)}>
                Start over
              </button>
            </div>
          </div>
        )}
        {unfinished && !uploading && !confirmResume && (
          <p>An upload did not finish. Choose the same files again to carry on from where it stopped, or cancel it below.</p>
        )}
        {uploading && (
          <div className="upload-progress glass" role="progressbar" aria-valuenow={progress} aria-valuemin={0} aria-valuemax={100}>
            <div className="upload-progress__bar" style={{ width: `${progress}%` }} />
            <span className="upload-progress__label">Uploading {progress}%</span>
          </div>
        )}
        {error && (
          <p role="alert" className="upload-error">
            {error}
          </p>
        )}
      </div>

      <ul className="inbox-note-list">
        <li>The import can take a while. You can leave this page; it keeps going.</li>
        <li>
          Each mail goes through the same reading as forwarded mail, and shows up in{' '}
          <Link to="/processing">Processing</Link>.
        </li>
        <li>Mail is stored sealed, like forwarded mail. Only your password can open it.</li>
        <li>Only one import runs at a time, for every user of this server.</li>
        <li>
          Import old mail before importing bank statements for the same period. Statement import skips rows already
          captured from mail, but mail import does not check statement rows.
        </li>
      </ul>

      <h2 className="section-title">Your imports</h2>
      {loadError && (
        <p role="alert" className="upload-error">
          {loadError}
        </p>
      )}
      {imports === null && !loadError && <p className="inbox-note">Loading...</p>}
      {imports !== null && imports.length === 0 && <p className="inbox-note">No imports yet.</p>}
      {imports !== null && imports.length > 0 && (
        <ul className="inbox-list">
          {imports.map((imp) => (
            <li key={imp.id} className="glass inbox-row">
              <span className="inbox-row__from">{STATUS_TEXT[imp.status] || imp.status}</span>
              <span className="inbox-row__meta">{formatWhen(imp.created_at)}</span>
              <Counters imp={imp} />
              {imp.error && <p className="inbox-note inbox-note--error">{imp.error}</p>}
              {(isActive(imp) || imp.status === 'uploading') && (
                <div className="inbox-row__foot">
                  <span aria-live="polite" className="inbox-chip">
                    {imp.status === 'running' ? 'Importing' : imp.status === 'uploading' ? 'Not finished' : 'Waiting'}
                  </span>
                  <button
                    type="button"
                    className="inbox-link-btn inbox-link-btn--danger"
                    disabled={cancelling === imp.id}
                    onClick={() => cancel(imp.id)}
                  >
                    Cancel import
                  </button>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
