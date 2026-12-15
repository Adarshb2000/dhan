import { useCallback, useEffect, useState } from 'react'
import { listAccounts } from '../api/accounts.js'
import { listLockedDocuments } from '../api/documents.js'
import { getPortfolio, listImports, refreshPrices } from '../api/investments.js'
import ImportModal from '../components/investments/ImportModal.jsx'
import StatementsToReview from '../components/investments/StatementsToReview.jsx'
import { AccountTrades, UnassignedTrades } from '../components/investments/Trades.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { formatDate } from '../utils/format.js'
import { formatMoney } from '../utils/money.js'
import '../components/investments/Portfolio.css'

const OLD_SNAPSHOT_DAYS = 14

function daysSince(isoDate) {
  const parts = /^(\d{4})-(\d{2})-(\d{2})/.exec(isoDate || '')
  if (!parts) return 0
  const then = Date.UTC(Number(parts[1]), Number(parts[2]) - 1, Number(parts[3]))
  return Math.floor((Date.now() - then) / 86400000)
}

function tone(value) {
  const n = Number(value)
  return n > 0 ? 'positive' : n < 0 ? 'negative' : ''
}

function signed(value, currency) {
  const n = Number(value)
  return `${n > 0 ? '+' : ''}${formatMoney(value, currency)}`
}

function Stat({ label, children, className = '' }) {
  return (
    <div className={`portfolio-stat ${className}`}>
      <span className="portfolio-stat__label">{label}</span>
      <span className="amount portfolio-stat__value">{children}</span>
    </div>
  )
}

export default function Portfolio() {
  const toast = useToast()
  const [brokers, setBrokers] = useState(null)
  const [filter, setFilter] = useState('')
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [showImport, setShowImport] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [imports, setImports] = useState([])
  const [opened, setOpened] = useState(null)
  const [lockedCount, setLockedCount] = useState(0)

  const load = useCallback(async () => {
    setError('')
    try {
      const accounts = await listAccounts()
      setBrokers(accounts.filter((a) => a.type === 'brokerage' && a.is_active))
      setData(await getPortfolio(filter || undefined))
      try {
        setImports(await listImports('pending_review'))
      } catch {
        setImports([]) // the statements list is optional; the portfolio still renders
      }
      try {
        setLockedCount((await listLockedDocuments()).length)
      } catch {
        setLockedCount(0)
      }
    } catch (err) {
      setError(err.response?.data?.detail || 'Could not load your portfolio.')
    }
  }, [filter])

  useEffect(() => {
    load()
  }, [load])

  async function handleRefresh() {
    setRefreshing(true)
    try {
      const res = await refreshPrices()
      if (res.running) {
        toast.info(res.detail || 'Refresh still running; prices will update shortly.')
        return
      }
      toast.success(res.updated ? `Prices updated for ${res.updated} holdings` : 'No new prices were available')
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not refresh prices.')
    } finally {
      setRefreshing(false)
    }
  }

  const hasHoldings = data?.accounts.some((a) => a.holdings.length > 0)
  const hasTrades = data?.accounts.some((a) => a.trades.length > 0 || a.held_trades.length > 0)

  return (
    <div className="page-container portfolio-page">
      <div className="page-header">
        <h1 className="page-title">Portfolio</h1>
        {brokers && brokers.length > 0 && data && (
          <div className="page-header__actions">
            <button type="button" className="btn btn-primary btn-sm" onClick={() => setShowImport(true)}>
              Import holdings
            </button>
            <button type="button" className="btn btn-secondary btn-sm" onClick={handleRefresh} disabled={refreshing}>
              {refreshing ? 'Refreshing…' : 'Refresh prices'}
            </button>
          </div>
        )}
      </div>

      {error && <div className="form-error">{error}</div>}

      <PullToRefresh onRefresh={load}>
        {!data && !error && <Skeleton count={3} height={90} />}

        {brokers && brokers.length === 0 && (
          <EmptyState
            title="No brokerage account yet"
            hint="Add an account of type Brokerage (one per broker, for example Zerodha or Groww), then import your holdings file."
          />
        )}

        {brokers && brokers.length > 0 && data && (
          <>
            <div className={`portfolio-layout${hasHoldings ? '' : ' portfolio-layout--single'}`}>
              {hasHoldings && (
                <div className="portfolio-layout__side">
                  <section className="portfolio-summary card" aria-label="Totals">
                    <Stat label="Current value" className="portfolio-summary__main">
                      {formatMoney(data.totals.value, data.currency)}
                    </Stat>
                    <Stat label="Invested">{formatMoney(data.totals.invested, data.currency)}</Stat>
                    <Stat label={data.totals.unpriced > 0 ? 'Gain (priced holdings only)' : 'Gain'}>
                      <span className={tone(data.totals.gain)}>
                        {signed(data.totals.gain, data.currency)}
                        {data.totals.gain_pct != null && ' '}
                        {data.totals.gain_pct != null && (
                          <span className="portfolio-stat__pct">
                            ({Number(data.totals.gain_pct) > 0 ? '+' : ''}
                            {data.totals.gain_pct}%)
                          </span>
                        )}
                      </span>
                    </Stat>
                  </section>

                  {data.totals.unpriced > 0 && (
                    <p className="portfolio-snapshot portfolio-snapshot--old">
                      {data.totals.unpriced} {data.totals.unpriced === 1 ? 'holding has' : 'holdings have'} no price yet. Value
                      and gain cover priced holdings only.
                    </p>
                  )}
                  <p className="portfolio-snapshot">
                    Prices are end of day from AMFI and NSE and may lag by a day. Holdings are shown in INR.
                  </p>
                </div>
              )}
              <div className="portfolio-layout__main">
                <StatementsToReview imports={imports} lockedCount={lockedCount} accounts={brokers} onOpen={setOpened} />
                <UnassignedTrades trades={data.unassigned_trades} accounts={brokers} onChanged={load} />

                {brokers.length > 1 && (
                  <select aria-label="Account filter" value={filter} onChange={(e) => setFilter(e.target.value)}>
                    <option value="">All brokerage accounts</option>
                    {brokers.map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.name}
                      </option>
                    ))}
                  </select>
                )}

                {!hasHoldings && !hasTrades ? (
                  <EmptyState
                    title="No holdings yet"
                    hint="Zerodha: open Console, go to Portfolio, then Holdings, and use Download (XLSX). Groww: open Stocks or Mutual Funds, then Holdings, and download the report. Then tap Import holdings."
                  />
                ) : (
                  data.accounts.map((acc) => {
                    const old = acc.snapshot_as_of && daysSince(acc.snapshot_as_of) > OLD_SNAPSHOT_DAYS
                    return (
                      <section key={acc.account_id} aria-label={acc.account_name}>
                        <div className="section-head">
                          <h2 className="section-head__title">{acc.account_name}</h2>
                          <span className={`section-head__aside portfolio-snapshot${old ? ' portfolio-snapshot--old' : ''}`}>
                            {acc.holdings.length === 0 ? 'No holdings imported yet' : `Snapshot from ${formatDate(acc.snapshot_as_of) || 'unknown'}`}
                          </span>
                        </div>
                        {old && (
                          <p className="portfolio-snapshot portfolio-snapshot--old">
                            This snapshot is over {OLD_SNAPSHOT_DAYS} days old. Import a fresh holdings file after your latest trades.
                          </p>
                        )}
                        <div className="holdings card card--flush">
                          {acc.holdings.map((h) => (
                            <div key={h.id} className="holding">
                              <span className="holding__name">
                                {h.name}
                                {h.stale && <span className="badge-stale">{h.price == null ? 'no price' : 'stale'}</span>}
                              </span>
                              <span className="amount holding__value">
                                {h.value == null ? '-' : formatMoney(h.value, data.holdings_currency)}
                              </span>
                              <span className="holding__meta">
                                {Number(h.quantity)} × {h.price == null ? '-' : formatMoney(h.price, data.holdings_currency)}
                                {h.price_date ? ` (${formatDate(h.price_date)})` : ''}
                                {' · avg '}
                                {h.avg_cost == null ? '-' : formatMoney(h.avg_cost, data.holdings_currency)}
                              </span>
                              <span className={`holding__gain ${tone(h.gain)}`}>
                                {h.gain == null
                                  ? ''
                                  : `${signed(h.gain, data.holdings_currency)}${h.gain_pct != null ? ` (${h.gain_pct}%)` : ''}`}
                              </span>
                            </div>
                          ))}
                        </div>
                        <AccountTrades account={acc} onChanged={load} />
                      </section>
                    )
                  })
                )}
              </div>
            </div>
          </>
        )}
      </PullToRefresh>

      {opened && brokers && (
        <ImportModal
          accounts={brokers}
          initialPreview={opened}
          onClose={() => setOpened(null)}
          onDone={(message) => {
            toast.success(message)
            setOpened(null)
            load()
          }}
        />
      )}

      {showImport && brokers && (
        <ImportModal
          accounts={brokers}
          defaultAccountId={filter || undefined}
          onClose={() => setShowImport(false)}
          onDone={(message) => {
            toast.success(message)
            setShowImport(false)
            load()
          }}
        />
      )}
    </div>
  )
}
