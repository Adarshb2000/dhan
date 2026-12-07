import { NavLink } from 'react-router-dom'
import { useReviewCount } from '../../context/ReviewCountContext.jsx'
import '../review/Review.css'
import './BottomNav.css'

const TABS = [
  { to: '/', label: 'Dashboard', icon: '▦' },
  { to: '/transactions', label: 'Transactions', icon: '⇄' },
  { to: '/accounts', label: 'Accounts', icon: '◫' },
  { to: '/categories', label: 'Categories', icon: '☰' },
  { to: '/more', label: 'More', icon: '⋯' },
]

export default function BottomNav() {
  const { count, pulse } = useReviewCount()
  return (
    <nav className="bottom-nav glass-strong" aria-label="Primary">
      {TABS.map((tab) => (
        <NavLink
          key={tab.to}
          to={tab.to}
          end={tab.to === '/'}
          className={({ isActive }) => `bottom-nav__tab${isActive ? ' bottom-nav__tab--active' : ''}`}
        >
          <span className="bottom-nav__icon">
            {tab.icon}
            {tab.to === '/more' && count > 0 && (
              <span
                className={`review-badge${pulse ? ' review-badge--pulse' : ''}`}
                aria-label={`${count} items to review`}
              >
                {count > 99 ? '99+' : count}
              </span>
            )}
          </span>
          <span className="bottom-nav__label">{tab.label}</span>
        </NavLink>
      ))}
    </nav>
  )
}

