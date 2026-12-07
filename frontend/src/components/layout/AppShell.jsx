import { useState } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import BottomNav from './BottomNav.jsx'
import ErrorBoundary from './ErrorBoundary.jsx'
import OfflineBanner from './OfflineBanner.jsx'
import QuickActions from './QuickActions.jsx'
import useRouteDirection from './useRouteDirection.js'
import OnboardingTour, { onboardingKey } from '../onboarding/OnboardingTour.jsx'
import { ReviewCountProvider } from '../../context/ReviewCountContext.jsx'
import { useAuth } from '../../context/AuthContext.jsx'
import '../upload/Upload.css'
import './Shell.css'

export default function AppShell() {
  const { pathname } = useLocation()
  const { user } = useAuth()
  const direction = useRouteDirection()
  const [tourDone, setTourDone] = useState(false)
  const showTour = user && !tourDone && !localStorage.getItem(onboardingKey(user.id))

  return (
    <ReviewCountProvider>
      <div className="app-shell">
        <OfflineBanner />
        <main className="app-shell__content">
          <ErrorBoundary key={pathname}>
            <div key={pathname} className={`route-view route-view--${direction}`}>
              <Outlet />
            </div>
          </ErrorBoundary>
        </main>
        <QuickActions />
        <BottomNav />
        {showTour && <OnboardingTour userId={user.id} onDone={() => setTourDone(true)} />}
      </div>
    </ReviewCountProvider>
  )
}
