import { useCallback, useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { listAccounts } from '../api/accounts.js'
import { listImports as listHoldingImports } from '../api/investments.js'
import { getCurrentMailAddress, listMailImports } from '../api/mail.js'
import { listStatementImports } from '../api/statements.js'
import ImportModal from '../components/investments/ImportModal.jsx'
import StatementUpload from '../components/statements/StatementUpload.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { copyText, formatWhen } from '../mail/format.js'
import ImportMail from './ImportMail.jsx'
import '../components/mail/Inbox.css'
import '../components/upload/Upload.css'
import '../components/sync/Sync.css'

const RECENT_LIMIT = 10
const MAIL_STATUS = {
  uploading: 'Upload not finished',
  queued: 'Waiting to start',
  running: 'Importing',
  done: 'Done',
  failed: 'Failed',
  cancelled: 'Cancelled',
}
const STATEMENT_STATUS = {
  processing: 'Reading',
  needs_password: 'Needs a password',
  pending_review: 'Check and add',
  applied: 'Added',
  discarded: 'Discarded',
}
const HOLDING_STATUS = {
  needs_password: 'Needs a password',
  pending_review: 'Check and apply',
  applied: 'Applied',
  discarded: 'Discarded',
}

function Card({ id, title, lead, reach, children }) {
  return (
    <section id={id} className="sync-section" aria-label={title}>
      <h2 className="section-head__title sync-card__title">{title}</h2>
      <div className="sync-card card">
        <p className="sync-card__lead">{lead}</p>
        {reach && <p className="sync-card__reach">{reach}</p>}
        {children}
      </div>
    </section>
  )
}

// What the three import endpoints already return, newest first. No aggregate endpoint: three calls.
function recentRows(statements, mail, holdings) {
  const rows = [
    ...statements.map((s) => ({
      key: `s-${s.id}`,
      kind: 'Statement',
      name: s.filename,
      detail: [s.account_name, s.rows ? `${s.rows} rows` : null].filter(Boolean).join(' · '),
      status: STATEMENT_STATUS[s.status] || s.status,
      at: s.created_at,
      to: s.status === 'discarded' ? null : s.status === 'applied' ? '/review' : `/upload/statement/${s.id}`,
    })),
    ...mail.map((m) => ({
      key: `m-${m.id}`,
      kind: 'Mail',
      name: 'Old mail import',
      detail: m.total > 0 ? `${m.stored} stored of ${m.total}` : null,
      status: MAIL_STATUS[m.status] || m.status,
      at: m.created_at,
      to: '/processing',
    })),
    ...holdings.map((h) => ({
      key: `h-${h.id}`,
      kind: 'Holdings',
      name: h.filename,
      detail: h.row_count ? `${h.row_count} holdings` : null,
      status: HOLDING_STATUS[h.status] || h.status,
      at: h.created_at,
      to: '/portfolio',
    })),
  ]
  return rows.sort((a, b) => new Date(b.at) - new Date(a.at)).slice(0, RECENT_LIMIT)
}

function RecentImports({ tick }) {
  const [rows, setRows] = useState(null)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    let live = true
    Promise.all([listStatementImports(), listMailImports(), listHoldingImports()])
      .then(([s, m, h]) => {
        if (!live) return
        setRows(recentRows(s, m, h))
        setFailed(false)
      })
      .catch(() => live && setFailed(true))
    return () => {
      live = false
    }
  }, [tick])

  return (
    <Card id="recent" title="Recent imports" lead="The last 10 things you brought in, newest first.">
      {failed && (
        <p role="alert" className="upload-error">
          Could not load your imports.
        </p>
      )}
      {rows === null && !failed && <p className="sync-hint">Loading...</p>}
      {rows !== null && rows.length === 0 && <p className="sync-hint">Nothing imported yet.</p>}
      {rows !== null && rows.length > 0 && (
        <ul className="sync-recent">
          {rows.map((r) => {
            const inner = (
              <>
                <span className="sync-kind">{r.kind}</span>
                <span className="sync-recent__main">
                  <span className="sync-recent__name">{r.name}</span>
                  <span className="sync-hint">{[formatWhen(r.at), r.detail].filter(Boolean).join(' · ')}</span>
                </span>
                <span className="sync-recent__status">{r.status}</span>
              </>
            )
            return (
              <li key={r.key}>
                {r.to ? (
                  <Link to={r.to} className="sync-recent__row">
                    {inner}
                  </Link>
                ) : (
                  <div className="sync-recent__row">{inner}</div>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </Card>
  )
}

function Forwarding() {
  const toast = useToast()
  const [info, setInfo] = useState(null)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    getCurrentMailAddress()
      .then(setInfo)
      .catch(() => setFailed(true))
  }, [])

  async function copy() {
    if (await copyText(info.address)) toast.success('Address copied')
    else toast.error('Could not copy. Select the text and copy it by hand.')
  }

  return (
    <Card
      id="forwarding"
      title="Mail forwarding"
      lead="Forward bank and card mail to your paisa address and new mail is read as it arrives."
      reach="From now on. Use Old mail to bring in what you already have."
    >
      {failed && <p className="sync-hint">Could not load your address. Try again later.</p>}
      {!info && !failed && <p className="sync-hint">Loading...</p>}
      {info && !info.enabled && <p className="sync-hint">Mail is not set up on this server.</p>}
      {info?.enabled && !info.address && (
        <>
          <p className="sync-hint">No address yet. It is made when you open the forwarding setup.</p>
          <div className="sync-actions">
            <Link to="/inbox/connect" className="btn btn-primary">
              Set up forwarding
            </Link>
          </div>
        </>
      )}
      {info?.enabled && info.address && (
        <>
          <code className="inbox-query">{info.address}</code>
          <div className="sync-actions">
            <button type="button" className="btn btn-primary" onClick={copy}>
              Copy address
            </button>
            <Link to="/inbox/connect" className="btn btn-secondary">
              Set up forwarding
            </Link>
          </div>
        </>
      )}
    </Card>
  )
}

export default function Sync() {
  const toast = useToast()
  const { hash } = useLocation()
  const [accounts, setAccounts] = useState(null)
  const [showHoldings, setShowHoldings] = useState(false)
  const [tick, setTick] = useState(0)
  const bump = useCallback(() => setTick((t) => t + 1), [])

  useEffect(() => {
    listAccounts()
      .then(setAccounts)
      .catch(() => setAccounts([]))
  }, [])

  // /sync#mail scrolls to the section once the page has drawn it.
  useEffect(() => {
    if (!hash) return
    document.getElementById(hash.slice(1))?.scrollIntoView({ block: 'start' })
  }, [hash, accounts])

  const brokers = (accounts || []).filter((a) => a.type === 'brokerage' && a.is_active)

  return (
    <div className="page-container page-container--narrow sync-page">
      <h1 className="page-title">Sync data</h1>
      <p className="sync-intro">Bring in what you already have. Each part says what it reads and how far back it goes.</p>

      <Card
        id="statements"
        title="Bank and card statements"
        lead="Upload a statement from your bank or card. You check the rows before anything is added."
        reach="CSV, Excel or PDF, up to 10 MB and 5000 rows. As far back as the file goes."
      >
        {accounts === null ? <p className="sync-hint">Loading...</p> : <StatementUpload accounts={accounts} />}
      </Card>

      <Card
        id="mail"
        title="Old mail"
        lead="Import an exported mailbox to pick up bank and card alerts you already have."
        reach="Mailbox files (Apple Mail folders too), one .zip, or up to 500 .eml files. As far back as the mail goes."
      >
        <ImportMail onChange={bump} />
      </Card>

      <Forwarding />

      <Card
        id="holdings"
        title="Holdings"
        lead="Upload a holdings statement from your broker. It shows what changes before you apply it."
        reach="Shows what you hold on the statement date. It does not bring in past trades."
      >
        {accounts === null ? (
          <p className="sync-hint">Loading...</p>
        ) : brokers.length === 0 ? (
          <p className="sync-hint">
            Add a brokerage account first, in <Link to="/accounts">Accounts</Link>.
          </p>
        ) : (
          <div className="sync-actions">
            <button type="button" className="btn btn-primary" onClick={() => setShowHoldings(true)}>
              Import holdings
            </button>
            <Link to="/portfolio" className="btn btn-secondary">
              Open Portfolio
            </Link>
          </div>
        )}
      </Card>

      <RecentImports tick={tick} />

      {showHoldings && (
        <ImportModal
          accounts={brokers}
          onClose={() => setShowHoldings(false)}
          onDone={(message) => {
            toast.success(message)
            setShowHoldings(false)
            bump()
          }}
        />
      )}
    </div>
  )
}
