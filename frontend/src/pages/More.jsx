import { Link, useNavigate } from 'react-router-dom'
import '../components/review/Review.css'
import { useAuth } from '../context/AuthContext.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'

export default function More() {
  const { user, logout } = useAuth()
  const navigate = useNavigate()
  const { count } = useReviewCount()

  function handleLogout() {
    logout()
    navigate('/login')
  }

  return (
    <div className="page-container">
      <h1 className="section-title">More</h1>

      <div className="glass animate-fade-in" style={{ padding: 'var(--space-6)' }}>
        {user && (
          <>
            <p style={{ fontWeight: 700 }}>{user.name}</p>
            <p style={{ color: 'var(--text-secondary)', fontSize: 'var(--font-size-sm)' }}>@{user.username}</p>
            <p style={{ color: 'var(--text-muted)', fontSize: 'var(--font-size-xs)', marginTop: 'var(--space-1)' }}>
              {user.default_currency} · since {new Date(user.created_at).toLocaleDateString()}
            </p>
          </>
        )}

        <nav className="more-links" style={{ marginTop: 'var(--space-6)', display: 'flex', flexDirection: 'column', gap: 'var(--space-2)' }}>
          <Link to="/review" className="btn btn-ghost btn-block review-link">
            Review
            {count > 0 && <span className="review-badge review-badge--inline">{count > 99 ? '99+' : count}</span>}
          </Link>
          <Link to="/processing" className="btn btn-ghost btn-block">
            Processing
          </Link>
          <Link to="/sync" className="btn btn-ghost btn-block">
            Sync data
          </Link>
          <Link to="/inbox" className="btn btn-ghost btn-block">
            Inbox
          </Link>
          <Link to="/inbox/connect" className="btn btn-ghost btn-block">
            Connect email
          </Link>
          <Link to="/upload" className="btn btn-ghost btn-block">
            Upload receipt
          </Link>
          <Link to="/categories" className="btn btn-ghost btn-block">
            Categories
          </Link>
          <Link to="/budgets" className="btn btn-ghost btn-block">
            Budgets
          </Link>
          <Link to="/tags" className="btn btn-ghost btn-block">
            Tags
          </Link>
          <Link to="/splits" className="btn btn-ghost btn-block">
            Splits
          </Link>
          <Link to="/settings" className="btn btn-ghost btn-block">
            Settings
          </Link>
          {user?.is_admin && (
            <Link to="/admin/users" className="btn btn-ghost btn-block">
              Manage users
            </Link>
          )}
        </nav>

        <div style={{ marginTop: 'var(--space-6)' }}>
          <button type="button" className="btn btn-ghost btn-block" onClick={handleLogout}>
            Log out
          </button>
        </div>
      </div>
    </div>
  )
}
