import { useState } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import BottomNav from './BottomNav.jsx'
import Sidebar from './Sidebar.jsx'
import ErrorBoundary from './ErrorBoundary.jsx'
import OfflineBanner from './OfflineBanner.jsx'
import QuickActions from './QuickActions.jsx'
import useRouteDirection from './useRouteDirection.js'
import OnboardingTour, { onboardingKey } from '../onboarding/OnboardingTour.jsx'
import { ReviewCountProvider } from '../../context/ReviewCountContext.jsx'
import { AccessRequestsProvider } from '../../context/AccessRequestsContext.jsx'
import { useAuth } from '../../context/AuthContext.jsx'
import '../upload/Upload.css'
import './Shell.css'

// Keyboard users skip the sidebar (or bottom bar): focus lands on <main>, without adding "#main" to the URL.
function skipToContent(e) {
  e.preventDefault()
  document.getElementById('main')?.focus()
}

export default function AppShell() {
  const { pathname } = useLocation()
  const { user } = useAuth()
  const direction = useRouteDirection()
  const [tourDone, setTourDone] = useState(false)
  const showTour = user && !tourDone && !localStorage.getItem(onboardingKey(user.id))

  return (
    <ReviewCountProvider>
      <AccessRequestsProvider>
        <div className="app-shell">
          <a href="#main" className="skip-link" onClick={skipToContent}>
            Skip to content
          </a>
          <Sidebar />
          <div className="app-shell__column">
            <OfflineBanner />
            <main className="app-shell__content" id="main" tabIndex={-1}>
              <ErrorBoundary key={pathname}>
                <div key={pathname} className={`route-view route-view--${direction}`}>
                  <Outlet />
                </div>
              </ErrorBoundary>
            </main>
          </div>
          <QuickActions variant="fab" />
          <BottomNav />
          {showTour && <OnboardingTour userId={user.id} onDone={() => setTourDone(true)} />}
        </div>
      </AccessRequestsProvider>
    </ReviewCountProvider>
  )
}
