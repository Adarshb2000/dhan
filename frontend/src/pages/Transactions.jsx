import { useCallback, useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { deleteTransaction, getTransaction, listTransactions } from '../api/transactions.js'
import { listAccounts } from '../api/accounts.js'
import { listCategories } from '../api/categories.js'
import { listTags } from '../api/tags.js'
import SearchBar from '../components/transactions/SearchBar.jsx'
import TransactionFilters from '../components/transactions/TransactionFilters.jsx'
import { filterChips, filtersFromParams, paramsWithFilters, withoutChip } from '../components/transactions/filterModel.js'
import TransactionList from '../components/transactions/TransactionList.jsx'
import TransactionForm from '../components/transactions/TransactionForm.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import { useToast } from '../context/ToastContext.jsx'
import '../components/transactions/Transactions.css'

const PAGE_SIZE = 20

export default function Transactions() {
  const [searchParams, setSearchParams] = useSearchParams()
  const { user } = useAuth()
  const toast = useToast()
  const [items, setItems] = useState(null)
  const [page, setPage] = useState(1)
  const [total, setTotal] = useState(0)
  const [totalPages, setTotalPages] = useState(0)
  const [search, setSearch] = useState('')
  // The applied filters live in the URL (?date_from=&date_to=&type=&tag_ids=...): a reload or Back keeps them and a
  // link shares them. The tags deep link (/transactions?tag_ids=<id>) is the same thing.
  // Keyed by the filter params alone: clearing `new=1` (or any other param) neither refetches nor resets the page.
  const filtersKey = paramsWithFilters(new URLSearchParams(), filtersFromParams(searchParams)).toString()
  const filters = useMemo(() => filtersFromParams(new URLSearchParams(filtersKey)), [filtersKey])
  const [accounts, setAccounts] = useState([])
  const [categories, setCategories] = useState([])
  const [tags, setTags] = useState([])
  const [error, setError] = useState('')
  const [showForm, setShowForm] = useState(false)
  const [editing, setEditing] = useState(null)
  const [reloadKey, setReloadKey] = useState(0)
  // Filters changed from anywhere (Apply, a chip, Back/Forward): start again at page 1, before the fetch runs.
  const [seenFiltersKey, setSeenFiltersKey] = useState(filtersKey)
  if (seenFiltersKey !== filtersKey) {
    setSeenFiltersKey(filtersKey)
    setPage(1)
  }

  // "Add transaction" from the quick-actions menu: open the form, then clear
  // the param so it can fire again (also works when already on this page).
  useEffect(() => {
    if (searchParams.get('new') === '1') {
      setShowForm(true)
      const next = new URLSearchParams(searchParams)
      next.delete('new')
      setSearchParams(next, { replace: true })
    }
  }, [searchParams, setSearchParams])

  useEffect(() => {
    listAccounts().then(setAccounts).catch(() => {})
    listCategories().then(setCategories).catch(() => {})
    listTags().then(setTags).catch(() => {})
  }, [])

  const load = useCallback(async () => {
    setError('')
    try {
      const data = await listTransactions({
        page,
        per_page: PAGE_SIZE,
        search: search || undefined,
        ...filters,
      })
      setItems(data.items)
      setTotal(data.total)
      setTotalPages(data.total_pages)
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load transactions.')
    }
  }, [page, search, filters])

  useEffect(() => {
    load()
  }, [load, reloadKey])

  async function handleEdit(tx) {
    setError('')
    try {
      // The list row has no components/tags; the form needs the full detail.
      setEditing(await getTransaction(tx.id))
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load transaction.')
    }
  }

  async function handleDelete(tx) {
    if (!window.confirm(`Delete "${tx.description}"?`)) return
    setError('')
    try {
      await deleteTransaction(tx.id)
      setReloadKey((prev) => prev + 1)
      toast.success('Transaction deleted')
    } catch (err) {
      toast.fromError(err, 'Could not delete transaction.')
    }
  }

  function applyFilters(next) {
    setSearchParams((current) => paramsWithFilters(current, next))
    setPage(1)
  }

  function resetFilters() {
    applyFilters({})
  }

  const chips = filterChips(filters, { accounts, categories, tags })

  return (
    <div className="page-container transactions-page">
      <div className="page-header">
        <h1 className="page-title">Transactions</h1>
        <div className="page-header__actions">
          <button type="button" className="btn btn-secondary btn-sm hide-mobile" onClick={() => setShowForm(true)}>
            Add transaction
          </button>
        </div>
      </div>

      <div className="transactions-layout">
        <aside className="transactions-layout__tools">
          <SearchBar value={search} onChange={setSearch} />

          <TransactionFilters
            accounts={accounts}
            categories={categories}
            tags={tags}
            filters={filters}
            onApply={applyFilters}
            onReset={resetFilters}
          />
        </aside>

        <div className="transactions-layout__list">
          {chips.length > 0 && (
            <div className="txn-chips" aria-label="Applied filters">
              {chips.map((chip) => (
                <button
                  key={chip.id}
                  type="button"
                  className="chip chip--accent"
                  aria-label={`Remove filter: ${chip.label}`}
                  onClick={() => applyFilters(withoutChip(filters, chip))}
                >
                  {chip.label} ×
                </button>
              ))}
            </div>
          )}

          {error && <div className="form-error">{error}</div>}

          <PullToRefresh onRefresh={load}>
            {!items && !error && <Skeleton count={5} height={60} />}

            {items && (
              <TransactionList
                transactions={items}
                defaultCurrency={user?.default_currency}
                onEdit={handleEdit}
                onDelete={handleDelete}
                onAdd={() => setShowForm(true)}
              />
            )}
          </PullToRefresh>

          {items && totalPages > 1 && (
            <div className="pagination">
              <button
                type="button"
                className="btn btn-secondary"
                disabled={page <= 1}
                onClick={() => setPage((prev) => prev - 1)}
              >
                ← Prev
              </button>
              <span className="pagination__info">
                Page {page} of {totalPages} · {total} total
              </span>
              <button
                type="button"
                className="btn btn-secondary"
                disabled={page >= totalPages}
                onClick={() => setPage((prev) => prev + 1)}
              >
                Next →
              </button>
            </div>
          )}

        </div>
      </div>

      {editing && (
        <TransactionForm
          accounts={accounts}
          categories={categories}
          tags={tags}
          transaction={editing}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null)
            setReloadKey((prev) => prev + 1)
            toast.success('Transaction saved')
          }}
        />
      )}

      {showForm && (
        <TransactionForm
          accounts={accounts}
          categories={categories}
          tags={tags}
          onClose={() => setShowForm(false)}
          onSaved={() => {
            setShowForm(false)
            setReloadKey((prev) => prev + 1)
            toast.success('Transaction added')
          }}
        />
      )}
    </div>
  )
}
