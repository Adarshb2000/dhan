import { useToast } from '../context/ToastContext.jsx'
import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { deleteTransaction, getTransaction } from '../api/transactions.js'
import { listEvidence, undoDuplicate } from '../api/review.js'
import { listAccounts } from '../api/accounts.js'
import { listCategories } from '../api/categories.js'
import { listTags } from '../api/tags.js'
import TransactionForm from '../components/transactions/TransactionForm.jsx'
import SplitEditor from '../components/splits/SplitEditor.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import { formatDate, formatTime } from '../utils/format.js'
import { formatDefaultEquivalent, formatMoney } from '../utils/money.js'
import '../components/transactions/Transactions.css'

export default function TransactionDetail() {
  const { id } = useParams()
  const navigate = useNavigate()
  const { user } = useAuth()
  const toast = useToast()
  const [tx, setTx] = useState(null)
  const [accounts, setAccounts] = useState([])
  const [categories, setCategories] = useState([])
  const [tags, setTags] = useState([])
  const [error, setError] = useState('')
  const [showForm, setShowForm] = useState(false)
  const [confirmingDelete, setConfirmingDelete] = useState(false)
  const [sources, setSources] = useState([])

  async function load() {
    setError('')
    try {
      setTx(await getTransaction(id))
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load transaction.')
    }
  }

  useEffect(() => {
    load()
    listAccounts().then(setAccounts).catch(() => {})
    listCategories().then(setCategories).catch(() => {})
    listTags().then(setTags).catch(() => {})
    listEvidence(id).then(setSources).catch(() => setSources([]))
  }, [id])

  async function handleUndo(evidenceId) {
    try {
      const result = await undoDuplicate(evidenceId)
      toast.success('Kept as its own transaction. Check it in Review.')
      if (result?.transaction?.id) navigate('/review')
      else load()
    } catch (err) {
      toast.fromError(err, 'Could not undo that.')
    }
  }

  async function handleDelete() {
    setError('')
    try {
      await deleteTransaction(id)
      toast.success('Transaction deleted')
      navigate('/transactions')
    } catch (err) {
      toast.fromError(err, 'Could not delete transaction.')
    }
  }

  if (error) {
    return (
      <div className="page-container">
        <Link to="/transactions" className="back-link">
          ← Back to transactions
        </Link>
        <div className="form-error">{error}</div>
      </div>
    )
  }

  if (!tx) {
    return (
      <div className="page-container">
        <Skeleton count={3} height={72} />
      </div>
    )
  }

  const amountSign = tx.type === 'expense' ? '−' : tx.type === 'income' ? '+' : ''
  const legs =
    tx.type === 'transfer'
      ? `${tx.source_account_name} → ${tx.destination_account_name}`
      : tx.source_account_name || tx.destination_account_name

  return (
    <div className="page-container">
      <Link to="/transactions" className="back-link">
        ← Back to transactions
      </Link>

      <div className={`txn-detail__header glass txn-detail__amount--${tx.type}`}>
        <div className="txn-detail__amount">
          {amountSign}
          {formatMoney(tx.total_amount, tx.currency)}
        </div>
        {formatDefaultEquivalent(tx.amount_in_default, tx.currency, user?.default_currency) && (
          <div className="txn-detail__meta">
            {formatDefaultEquivalent(tx.amount_in_default, tx.currency, user?.default_currency)} @ {tx.exchange_rate}
          </div>
        )}
        <div className="txn-detail__desc">{tx.description}</div>
        <div className="txn-detail__meta">
          {formatDate(tx.date)}{formatTime(tx.date, tx.time_precision) ? ` ${formatTime(tx.date, tx.time_precision)}` : ''} · {legs}
        </div>
      </div>

      <div className="txn-detail__actions">
        <button type="button" className="btn btn-ghost" onClick={() => setShowForm(true)}>
          Edit
        </button>
        {confirmingDelete ? (
          <button type="button" className="btn btn-danger" onClick={handleDelete}>
            Confirm delete?
          </button>
        ) : (
          <button type="button" className="btn btn-ghost" onClick={() => setConfirmingDelete(true)}>
            Delete
          </button>
        )}
      </div>

      {tx.components.length > 0 && (
        <>
          <h2 className="section-title">Components</h2>
          <div className="components-list glass">
            {tx.components.map((component) => (
              <div key={component.id} className="component-row">
                <div className="component-row__body">
                  <div className="component-row__name">{component.category_name || 'Uncategorised'}</div>
                  <div className="component-row__path">{component.category_path || ''}</div>
                </div>
                <div className="component-row__amount">
                  {formatMoney(component.amount, tx.currency)}
                  {Number(component.net_amount) !== Number(component.amount) && (
                    <span className="transaction-row__native">net {formatMoney(component.net_amount, tx.currency)}</span>
                  )}
                </div>
              </div>
            ))}
          </div>
        </>
      )}

      {sources.length > 0 && (
        <>
          <h2 className="section-title">Sources</h2>
          <div className="components-list glass">
            {sources.map((source) => (
              <div key={source.id} className="component-row">
                <div className="component-row__body">
                  <div className="component-row__name">
                    {{ sms: 'SMS', email: 'Email', statement_row: 'Statement row', receipt: 'Receipt' }[source.kind] || source.kind}
                    {source.link === 'duplicate' ? ' (a copy of the same purchase)' : ''}
                  </div>
                  <div className="component-row__path">
                    {formatDate(source.occurred_at)}
                    {formatTime(source.occurred_at, source.time_precision) ? ` ${formatTime(source.occurred_at, source.time_precision)}` : ''}
                    {source.reference ? ` · Ref ${source.reference}` : ''}
                  </div>
                  {source.reason && (
                    <div className="component-row__path" style={{ whiteSpace: 'normal', overflow: 'visible', textOverflow: 'clip' }}>
                      {source.reason}
                    </div>
                  )}
                </div>
                {source.undoable && (
                  <button type="button" className="btn btn-ghost" onClick={() => handleUndo(source.id)}>
                    Not the same, keep both
                  </button>
                )}
              </div>
            ))}
          </div>
        </>
      )}

      {tx.type !== 'transfer' && <SplitEditor transaction={tx} onChanged={load} />}

      {tx.tags.length > 0 && (
        <>
          <h2 className="section-title">Tags</h2>
          <div className="tag-list glass">
            {tx.tags.map((tag) => (
              <span key={tag.id} className="tag-option" style={{ padding: 'var(--space-2) var(--space-4)' }}>
                <span className="tag-option__dot" style={{ backgroundColor: tag.color }} />
                {tag.name}
              </span>
            ))}
          </div>
        </>
      )}

      {tx.notes && (
        <>
          <h2 className="section-title">Notes</h2>
          <p className="txn-detail__notes">{tx.notes}</p>
        </>
      )}

      {showForm && (
        <TransactionForm
          accounts={accounts}
          categories={categories}
          tags={tags}
          transaction={tx}
          onClose={() => setShowForm(false)}
          onSaved={() => {
            setShowForm(false)
            toast.success('Transaction saved')
            load()
          }}
        />
      )}
    </div>
  )
}
