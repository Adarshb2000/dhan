import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  cancelMailImport,
  filesFromFolder,
  getMailImportLimits,
  importKind,
  isEml,
  isMbox,
  isZip,
  listMailImports,
  sendMailImportFiles,
  startMailImport,
} from '../api/mail.js'
import { useToast } from '../context/ToastContext.jsx'
import { formatWhen } from '../mail/format.js'
import '../components/mail/Inbox.css'
import '../components/upload/Upload.css'

const POLL_MS = 5000
const DEFAULT_LIMITS = { max_mbox_files: 50, max_eml_files: 500 }
const APPLE_HELP = 'Apple Mail: choose the exported folder, or the file named mbox inside it.'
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

export function formatSize(bytes) {
  return bytes >= 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(2)} GB` : `${(bytes / 1024 ** 2).toFixed(1)} MB`
}

// Apple Mail writes a folder holding `mbox` and `table_of_contents`. A table of contents, a message file (.emlx)
// or an empty .mbox (a folder the browser passed as a file) means the folder was picked the wrong way.
function looksLikeAppleMail(file) {
  const name = file.name.toLowerCase()
  return name === 'table_of_contents' || name.endsWith('.emlx') || (name.endsWith('.mbox') && file.size === 0)
}

// Checks the chosen files before sending: several .mbox files (or files named mbox), one .zip, or .eml files.
// `limits` comes from the server (null until loaded: the size is then left to the server). Returns an error text or ''.
export function checkFiles(files, limits = null) {
  if (files.length === 0) return ''
  const lim = { ...DEFAULT_LIMITS, ...(limits || {}) }
  if (files.some(looksLikeAppleMail)) return APPLE_HELP
  const empty = files.find((f) => f.size === 0)
  if (empty) return `${empty.name} is empty: leave it out.`
  const kind = importKind(files)
  if (kind === null) {
    const known = files.every((f) => isMbox(f) || isZip(f) || isEml(f))
    return known
      ? 'Choose only one kind: .mbox files, one .zip, or .eml files.'
      : 'These are not mail exports. Choose .mbox files (or a file named mbox), one .zip, or .eml files.'
  }
  const total = files.reduce((sum, f) => sum + f.size, 0)
  if (lim.max_bytes && total > lim.max_bytes) {
    return `The files add up to ${formatSize(total)}; the limit is ${formatSize(lim.max_bytes)}.`
  }
  if (kind === 'mbox' && files.length > lim.max_mbox_files) {
    return `Choose up to ${lim.max_mbox_files} mailbox files at a time (you chose ${files.length}).`
  }
  if (kind === 'eml' && files.length > lim.max_eml_files) {
    return `Choose up to ${lim.max_eml_files} .eml files at a time (you chose ${files.length}).`
  }
  if (kind === 'zip' && files.length > 1) return `Choose one .zip file at a time (you chose ${files.length}).`
  return ''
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

// The old-mail import as a section of the Sync data page (its old route redirects to /sync#mail).
// onChange: called when an import starts, stops or is cancelled, so the page's Recent imports can refresh.
export default function ImportMail({ onChange }) {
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
  const folderInput = useRef(null)
  const [limits, setLimits] = useState(null)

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
    getMailImportLimits()
      .then(setLimits)
      .catch(() => {}) // the server checks the size anyway
    return () => inFlight.current?.abort()
  }, [load])

  const working = imports ? imports.some(isActive) : false
  const seen = useRef(null)
  useEffect(() => {
    if (seen.current !== null && seen.current !== working) onChange?.()
    seen.current = working
  }, [working, onChange])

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
    if (folderInput.current) folderInput.current.value = ''
    setFiles(chosen)
    setError(checkFiles(chosen, limits))
  }

  function pickFolder(e) {
    const chosen = filesFromFolder(Array.from(e.target.files || []))
    const picked = (e.target.files || []).length > 0
    if (input.current) input.current.value = ''
    setFiles(chosen)
    setError(picked && chosen.length === 0 ? `No mail files found in that folder. ${APPLE_HELP}` : checkFiles(chosen, limits))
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
      if (folderInput.current) folderInput.current.value = ''
      await load()
      onChange?.()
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
  const problem = checkFiles(files, limits)

  const open = (imports || []).filter((i) => isActive(i) || i.status === 'uploading') // finished ones are under Recent imports

  return (
    <>
      <details className="sync-how">
        <summary>How to export from Gmail</summary>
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
      </details>

      <details className="sync-how">
        <summary>How to export from Apple Mail</summary>
        <ol>
          <li>In Apple Mail, select a mailbox in the sidebar.</li>
          <li>Choose Mailbox, then Export Mailbox, and pick a place to save it.</li>
          <li>
            Apple writes a folder named after the mailbox (ending <code>.mbox</code>) that holds a file called{' '}
            <code>mbox</code>. Repeat for other mailboxes, or export them into one folder.
          </li>
          <li>Below, choose "Choose a folder" and pick that folder. A .zip of it works too.</li>
        </ol>
      </details>

      <details className="sync-how">
        <summary>How to export from Outlook</summary>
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
      </details>

      <div className="sync-field">
        <label htmlFor="sync-mail-files">Mail export files</label>
        <input id="sync-mail-files" ref={input} type="file" multiple onChange={pick} disabled={blocked} />
        <input ref={folderInput} type="file" webkitdirectory="" multiple hidden onChange={pickFolder} disabled={blocked} />
        <div className="sync-actions">
          <button type="button" className="btn btn-secondary" onClick={() => folderInput.current?.click()} disabled={blocked}>
            Choose a folder
          </button>
        </div>
        <p className="sync-hint">
          Apple Mail: Mailbox, then Export Mailbox. Then choose the exported folder. Or choose .mbox files, one .zip, or
          .eml files.
        </p>
        {files.length > 0 && !problem && (
          <p className="sync-hint">{files.length === 1 ? files[0].name : `${files.length} files chosen`}</p>
        )}
      </div>
      <div className="sync-actions">
        <button type="button" className="btn btn-primary" onClick={send} disabled={blocked || files.length === 0 || !!problem || !!confirmResume}>
          {uploading ? 'Uploading...' : 'Start import'}
        </button>
      </div>
      {working && !uploading && <p className="sync-hint">An import is already running. You can start another when it ends.</p>}
      {confirmResume && (
        <div role="alert" className="inbox-note">
          <p>
            Carrying on the unfinished upload of {confirmResume.file_sizes.length} file
            {confirmResume.file_sizes.length === 1 ? '' : 's'} (
            {(confirmResume.file_sizes.reduce((a, b) => a + b, 0) / (1024 * 1024)).toFixed(1)} MB).
          </p>
          <div className="sync-actions">
            <button type="button" className="btn btn-primary" onClick={() => go(confirmResume)}>
              Continue
            </button>
            <button type="button" className="btn btn-secondary" onClick={() => startOver(confirmResume)}>
              Start over
            </button>
          </div>
        </div>
      )}
      {unfinished && !uploading && !confirmResume && (
        <p className="sync-hint">An upload did not finish. Choose the same files again to carry on from where it stopped, or cancel it below.</p>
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
      {loadError && (
        <p role="alert" className="upload-error">
          {loadError}
        </p>
      )}

      {open.length > 0 && (
        <ul className="sync-running">
          {open.map((imp) => (
            <li key={imp.id} className="sync-running__row">
              <div>
                <strong>{STATUS_TEXT[imp.status] || imp.status}</strong>
                <span className="sync-hint"> · {formatWhen(imp.created_at)}</span>
                <Counters imp={imp} />
              </div>
              <button
                type="button"
                className="inbox-link-btn inbox-link-btn--negative sync-cancel"
                disabled={cancelling === imp.id}
                onClick={() => cancel(imp.id)}
              >
                Cancel import
              </button>
            </li>
          ))}
        </ul>
      )}

      <details className="sync-how">
        <summary>Good to know</summary>
        <ul>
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
      </details>
    </>
  )
}
