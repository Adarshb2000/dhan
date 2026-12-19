import { NavLink, useNavigate } from 'react-router-dom'
import { useAuth } from '../../context/AuthContext.jsx'
import { useAccessRequests } from '../../context/AccessRequestsContext.jsx'
import { useReviewCount } from '../../context/ReviewCountContext.jsx'
import QuickActions from './QuickActions.jsx'
import { SIDEBAR_GROUPS } from './navItems.js'
import './Sidebar.css'

// Desktop navigation (1024px and wider). Below that the bottom bar is shown and this is hidden by CSS.
export default function Sidebar() {
  const { user, logout } = useAuth()
  const { count } = useReviewCount()
  const { requests } = useAccessRequests()
  const badges = {
    review: { count, label: `${count} items to review` },
    requests: { count: requests.length, label: `${requests.length} requests waiting` },
  }
  const navigate = useNavigate()

  function handleLogout() {
    logout()
    navigate('/login')
  }

  return (
    <aside className="sidebar">
      <div className="sidebar__brand">Paisa</div>
      <QuickActions variant="sidebar" />
      <nav className="sidebar__nav" aria-label="Main">
        {SIDEBAR_GROUPS.map((group) => {
          const items = group.items.filter((i) => !i.admin || user?.is_admin)
          return (
            <div key={group.label} className="sidebar__group">
              <div className="sidebar__group-label">{group.label}</div>
              {items.map((item) => (
                <NavLink
                  key={item.to}
                  to={item.to}
                  end={item.end}
                  className={({ isActive }) => `sidebar__link${isActive ? ' sidebar__link--active' : ''}`}
                >
                  <span className="sidebar__icon" aria-hidden="true">
                    {item.icon}
                  </span>
                  <span className="sidebar__label">{item.label}</span>
                  {badges[item.badge]?.count > 0 && (
                    <span className="badge-count sidebar__badge" aria-label={badges[item.badge].label}>
                      {badges[item.badge].count > 99 ? '99+' : badges[item.badge].count}
                    </span>
                  )}
                </NavLink>
              ))}
            </div>
          )
        })}
      </nav>
      <div className="sidebar__footer">
        {user && (
          <div className="sidebar__user">
            <span className="sidebar__user-name">{user.name}</span>
            <span className="sidebar__user-handle">@{user.username}</span>
          </div>
        )}
        <button type="button" className="btn btn-secondary btn-sm sidebar__logout" onClick={handleLogout}>
          Log out
        </button>
      </div>
    </aside>
  )
}
