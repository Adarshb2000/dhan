import { Link, useNavigate } from 'react-router-dom'
import '../components/review/Review.css'
import { useAuth } from '../context/AuthContext.jsx'
import { useAccessRequests } from '../context/AccessRequestsContext.jsx'
import { useReviewCount } from '../context/ReviewCountContext.jsx'

function Group({ title, children }) {
  return (
    <section className="more-group" aria-label={title}>
      <h2 className="section-head__title more-group__title">{title}</h2>
      <nav className="more-links card card--flush">{children}</nav>
    </section>
  )
}

function Row({ to, children }) {
  return (
    <Link to={to} className="list-row more-row">
      <span className="list-row__main more-row__label">{children}</span>
      <span className="more-row__chevron" aria-hidden="true">
        ›
      </span>
    </Link>
  )
}

export default function More() {
  const { user, logout } = useAuth()
  const navigate = useNavigate()
  const { count } = useReviewCount()
  const { requests } = useAccessRequests()

  function handleLogout() {
    logout()
    navigate('/login')
  }

  return (
    <div className="page-container page-container--narrow more-page">
      <h1 className="page-title">More</h1>

      {user && (
        <div className="more-user card">
          <p className="more-user__name">{user.name}</p>
          <p className="more-user__handle">@{user.username}</p>
          <p className="more-user__meta">
            {user.default_currency} · since {new Date(user.created_at).toLocaleDateString()}
          </p>
        </div>
      )}

      <Group title="Intake">
        <Row to="/review">
          Review
          {count > 0 && <span className="badge-count more-row__badge">{count > 99 ? '99+' : count}</span>}
        </Row>
        <Row to="/processing">Processing</Row>
        <Row to="/upload">Upload receipt</Row>
        <Row to="/sync">Sync data</Row>
        <Row to="/inbox">Inbox</Row>
        <Row to="/inbox/connect">Connect email</Row>
      </Group>

      <Group title="Plan">
        <Row to="/categories">Categories</Row>
        <Row to="/budgets">Budgets</Row>
        <Row to="/tags">Tags</Row>
        <Row to="/splits">Splits</Row>
      </Group>

      <Group title="Account">
        <Row to="/settings">Settings</Row>
        {user?.is_admin && (
          <Row to="/admin/users">
            Manage users
            {requests.length > 0 && (
              <span className="badge-count more-row__badge">{requests.length > 99 ? '99+' : requests.length}</span>
            )}
          </Row>
        )}
      </Group>

      <button type="button" className="btn btn-secondary btn-block" onClick={handleLogout}>
        Log out
      </button>
    </div>
  )
}
