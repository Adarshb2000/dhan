import { NavLink, useLocation } from 'react-router-dom'
import { useAccessRequests } from '../../context/AccessRequestsContext.jsx'
import { useReviewCount } from '../../context/ReviewCountContext.jsx'
import { TABS } from './navItems.js'
import '../review/Review.css'
import './BottomNav.css'

export default function BottomNav() {
  const { count, pulse } = useReviewCount()
  const { requests } = useAccessRequests()
  // Review and Manage users both live in the More menu, so its badge counts both.
  const waiting = count + requests.length
  const waitingLabel = [count > 0 && `${count} items to review`, requests.length > 0 && `${requests.length} requests waiting`]
    .filter(Boolean)
    .join(', ')
  const { pathname } = useLocation()
  // Categories lives in the More menu: keep More highlighted there.
  const inMore = pathname === '/categories' || pathname.startsWith('/categories/')
  return (
    <nav className="bottom-nav" aria-label="Primary">
      {TABS.map((tab) => (
        <NavLink
          key={tab.to}
          to={tab.to}
          end={tab.to === '/'}
          className={({ isActive }) => `bottom-nav__tab${isActive || (tab.to === '/more' && inMore) ? ' bottom-nav__tab--active' : ''}`}
        >
          <span className="bottom-nav__icon" aria-hidden="true">
            {tab.icon}
          </span>
          {tab.to === '/more' && waiting > 0 && (
            <span
              className={`review-badge${pulse ? ' review-badge--pulse' : ''}`}
              aria-label={waitingLabel}
            >
              {waiting > 99 ? '99+' : waiting}
            </span>
          )}
          <span className="bottom-nav__label">{tab.label}</span>
        </NavLink>
      ))}
    </nav>
  )
}
