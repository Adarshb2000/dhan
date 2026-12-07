import { Link, Outlet, useLocation } from 'react-router-dom'
import BottomNav from './BottomNav.jsx'
import '../upload/Upload.css'

export default function AppShell() {
  const { pathname } = useLocation()
  return (
    <div className="app-shell">
      <main className="app-shell__content">
        <Outlet />
      </main>
      {pathname !== '/upload' && (
        <Link to="/upload" className="upload-fab" aria-label="Upload receipt">
          +
        </Link>
      )}
      <BottomNav />
    </div>
  )
}
