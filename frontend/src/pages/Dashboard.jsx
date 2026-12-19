import { useCallback, useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  getAccountBalances,
  getBudgetProgress,
  getRecent,
  getSpendingByCategory,
  getSpendingTrend,
  getSummary,
} from '../api/dashboard.js'
import InvestmentsTile from '../components/dashboard/InvestmentsTile.jsx'
import AccountStrip from '../components/dashboard/AccountStrip.jsx'
import BudgetBars from '../components/dashboard/BudgetBars.jsx'
import CategoryDonut from '../components/dashboard/CategoryDonut.jsx'
import HeroCard from '../components/dashboard/HeroCard.jsx'
import RecentList from '../components/dashboard/RecentList.jsx'
import TrendChart from '../components/dashboard/TrendChart.jsx'
import EmptyState from '../components/ui/EmptyState.jsx'
import PullToRefresh from '../components/ui/PullToRefresh.jsx'
import Skeleton from '../components/ui/Skeleton.jsx'
import { getPortfolio } from '../api/investments.js'
import { useAuth } from '../context/AuthContext.jsx'
import { useAccessRequests } from '../context/AccessRequestsContext.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'
import '../components/dashboard/Dashboard.css'

// Independent sections: one failing endpoint must not blank the whole page.
const SECTIONS = ['accounts', 'trend', 'categories', 'budgets', 'recent']

export default function Dashboard() {
  const { user } = useAuth()
  const { count: reviewCount } = useReviewCount()
  const { requests } = useAccessRequests()
  const navigate = useNavigate()
  const currency = user?.default_currency || 'INR'
  const [period, setPeriod] = useState('monthly')
  const [summary, setSummary] = useState(null)
  const [data, setData] = useState({})
  const [failed, setFailed] = useState({})
  const [loaded, setLoaded] = useState(false)
  const [portfolio, setPortfolio] = useState(null)

  const loadSummary = useCallback(async (p) => {
    try {
      setSummary(await getSummary(p))
      setFailed((f) => ({ ...f, summary: false }))
    } catch {
      setFailed((f) => ({ ...f, summary: true }))
    }
  }, [])

  const loadRest = useCallback(async () => {
    const calls = {
      accounts: getAccountBalances(),
      trend: getSpendingTrend(6),
      categories: getSpendingByCategory({ depth: 1 }),
      budgets: getBudgetProgress(),
      recent: getRecent(8),
    }
    const results = await Promise.allSettled(SECTIONS.map((key) => calls[key]))
    const next = {}
    const nextFailed = {}
    results.forEach((res, i) => {
      if (res.status === 'fulfilled') next[SECTIONS[i]] = res.value
      else nextFailed[SECTIONS[i]] = true
    })
    // Investments tile: only when the user has a brokerage account; failure just hides it.
    if (next.accounts?.accounts?.some((a) => a.type === 'brokerage')) {
      getPortfolio().then(setPortfolio, () => setPortfolio(null))
    } else {
      setPortfolio(null)
    }
    setData((d) => ({ ...d, ...next }))
    setFailed((f) => ({ ...f, ...Object.fromEntries(SECTIONS.map((k) => [k, Boolean(nextFailed[k])])) }))
    setLoaded(true)
  }, [])

  useEffect(() => {
    loadSummary(period)
  }, [period, loadSummary])

  useEffect(() => {
    loadRest()
  }, [loadRest])

  const refresh = useCallback(async () => {
    await Promise.all([loadSummary(period), loadRest()])
  }, [loadSummary, loadRest, period])

  const realAccounts = (data.accounts?.accounts || []).filter((a) => a.type !== 'splits')
  const brandNew = loaded && data.accounts && data.recent && realAccounts.length === 0 && data.recent.length === 0
  // Accounts but no transactions (after a reset, or before the first import). A brand-new user has the welcome card.
  const noActivity = loaded && !brandNew && data.recent?.length === 0

  return (
    <div className="page-container">
      <div className="page-header">
        <h1 className="page-title">Dashboard</h1>
      </div>
      {requests.length > 0 && (
        <section className="card dash-requests" aria-label="Requests">
          <p>
            {requests.length === 1 ? '1 person is' : `${requests.length} people are`} waiting for an account or a new password.
          </p>
          <Link to="/admin/users" className="btn btn-secondary">
            Open requests
          </Link>
        </section>
      )}
      <PullToRefresh onRefresh={refresh}>
        {!loaded && !summary && <Skeleton count={4} height={120} />}

        {noActivity && (
          <section className="card dash-empty" aria-label="Nothing here yet">
            <h2 className="section-title">Nothing here yet</h2>
            <p className="muted">
              {reviewCount > 0
                ? `You have ${reviewCount} item${reviewCount === 1 ? '' : 's'} waiting in Review.`
                : 'Add a receipt or bring in old data from Sync data.'}
            </p>
            <div className="dash-empty__links">
              {reviewCount > 0 && (
                <Link to="/review" className="btn btn-primary">
                  Open Review
                </Link>
              )}
              <Link to="/upload" className={reviewCount > 0 ? 'btn btn-secondary' : 'btn btn-primary'}>
                Add a receipt
              </Link>
              <Link to="/sync" className="btn btn-secondary">
                Sync data
              </Link>
            </div>
          </section>
        )}

        {brandNew ? (
          <EmptyState
            title="Welcome to Paisa"
            hint="Add your first account to start tracking spending, budgets and splits."
            actionLabel="Add an account"
            onAction={() => navigate('/accounts')}
          />
        ) : (
          <div className="dash">
            <div className="dash__col dash__col--main">
              <div className="dash__slot dash__slot--hero">
                {summary ? (
                  <HeroCard summary={summary} period={period} onPeriod={setPeriod} />
                ) : (
                  failed.summary && <p className="dash-error">Could not load your summary. Pull to retry.</p>
                )}
              </div>
              {data.trend && !noActivity && (
                <div className="dash__slot dash__slot--trend">
                  <TrendChart points={data.trend} currency={currency} />
                </div>
              )}
              {data.recent && !noActivity && (
                <div className="dash__slot dash__slot--recent">
                  <RecentList items={data.recent} defaultCurrency={currency} />
                </div>
              )}
            </div>
            <div className="dash__col dash__col--side">
              {data.accounts && (
                <div className="dash__slot dash__slot--accounts">
                  <AccountStrip data={data.accounts} />
                </div>
              )}
              {portfolio && (
                <div className="dash__slot dash__slot--invest">
                  <InvestmentsTile portfolio={portfolio} />
                </div>
              )}
              {data.categories && !noActivity && (
                <div className="dash__slot dash__slot--categories">
                  <CategoryDonut data={data.categories} />
                </div>
              )}
              {data.budgets && (
                <div className="dash__slot dash__slot--budgets">
                  <BudgetBars budgets={data.budgets} currency={currency} />
                </div>
              )}
            </div>
            {loaded && Object.values(failed).some(Boolean) && summary && (
              <p className="dash-error">Some sections could not load. Pull down to retry.</p>
            )}
          </div>
        )}
      </PullToRefresh>
    </div>
  )
}
