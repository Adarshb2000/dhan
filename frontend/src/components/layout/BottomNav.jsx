import { NavLink, useLocation } from 'react-router-dom'
import { useReviewCount } from '../../context/ReviewCountContext.jsx'
import { TABS } from './navItems.js'
import '../review/Review.css'
import './BottomNav.css'

export default function BottomNav() {
  const { count, pulse } = useReviewCount()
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
          {tab.to === '/more' && count > 0 && (
            <span
              className={`review-badge${pulse ? ' review-badge--pulse' : ''}`}
              aria-label={`${count} items to review`}
            >
              {count > 99 ? '99+' : count}
            </span>
          )}
          <span className="bottom-nav__label">{tab.label}</span>
        </NavLink>
      ))}
    </nav>
  )
}
