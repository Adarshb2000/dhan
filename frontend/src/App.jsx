import { Navigate, Route, Routes } from 'react-router-dom'
import { useAuth } from './context/AuthContext.jsx'
import AppShell from './components/layout/AppShell.jsx'
import Welcome from './pages/Welcome.jsx'
import Login from './pages/Login.jsx'
import SetPassword from './pages/SetPassword.jsx'
import Register from './pages/Register.jsx'
import Dashboard from './pages/Dashboard.jsx'
import Transactions from './pages/Transactions.jsx'
import TransactionDetail from './pages/TransactionDetail.jsx'
import Accounts from './pages/Accounts.jsx'
import AccountDetail from './pages/AccountDetail.jsx'
import Portfolio from './pages/Portfolio.jsx'
import Categories from './pages/Categories.jsx'
import Budgets from './pages/Budgets.jsx'
import Tags from './pages/Tags.jsx'
import Splits from './pages/Splits.jsx'
import Upload from './pages/Upload.jsx'
import StatementImport from './pages/StatementImport.jsx'
import StatementBatch from './pages/StatementBatch.jsx'
import Review from './pages/Review.jsx'
import Processing from './pages/Processing.jsx'
import More from './pages/More.jsx'
import Settings from './pages/Settings.jsx'
import ChangeCredentials from './pages/ChangeCredentials.jsx'
import AdminUsers from './pages/AdminUsers.jsx'
import Inbox from './pages/Inbox.jsx'
import InboxMessage from './pages/InboxMessage.jsx'
import Setup from './pages/Setup.jsx'
import ConnectEmail from './pages/ConnectEmail.jsx'
import Sync from './pages/Sync.jsx'

// Not signed in: a visitor sees what Paisa is; someone whose session just ended (expired, or logged out) signs in again.
function SignedOut() {
  const { sessionEnded } = useAuth()
  return <Navigate to={sessionEnded ? '/login' : '/welcome'} replace />
}

function RequireAuth({ children }) {
  const { isAuthenticated, user } = useAuth()
  if (!isAuthenticated) return <SignedOut />
  // Temporary password: nothing else is reachable until it is changed.
  if (user?.must_change_password) return <Navigate to="/change-credentials" replace />
  // First sign-in: the Set up page comes before anything else, once.
  if (user && user.setup_completed === false) return <Navigate to="/setup" replace />
  return children
}

function RequireAdmin({ children }) {
  const { user } = useAuth()
  if (!user?.is_admin) return <Navigate to="/" replace />
  return children
}

// Sign-up is a server setting: /register only exists while GET /auth/config allows it.
function RegisterGate({ children }) {
  const { allowSignup } = useAuth()
  if (allowSignup === null) return null
  if (!allowSignup) return <Navigate to="/login" replace />
  return children
}

function RequireChangeAuth({ children }) {
  const { isAuthenticated } = useAuth()
  if (!isAuthenticated) return <SignedOut />
  return children
}

function RedirectIfAuthed({ children }) {
  const { isAuthenticated } = useAuth()
  if (isAuthenticated) return <Navigate to="/" replace />
  return children
}

export default function App() {
  return (
    <Routes>
      <Route
        path="/welcome"
        element={
          <RedirectIfAuthed>
            <Welcome />
          </RedirectIfAuthed>
        }
      />
      <Route
        path="/login"
        element={
          <RedirectIfAuthed>
            <Login />
          </RedirectIfAuthed>
        }
      />
      <Route path="/set-password" element={<SetPassword />} />
      <Route
        path="/register"
        element={
          <RedirectIfAuthed>
            <RegisterGate>
              <Register />
            </RegisterGate>
          </RedirectIfAuthed>
        }
      />
      <Route
        path="/change-credentials"
        element={
          <RequireChangeAuth>
            <ChangeCredentials />
          </RequireChangeAuth>
        }
      />

      <Route
        path="/setup"
        element={
          <RequireChangeAuth>
            <Setup />
          </RequireChangeAuth>
        }
      />

      <Route
        element={
          <RequireAuth>
            <AppShell />
          </RequireAuth>
        }
      >
        <Route path="/" element={<Dashboard />} />
        <Route path="/transactions" element={<Transactions />} />
        <Route path="/transactions/:id" element={<TransactionDetail />} />
        <Route path="/accounts" element={<Accounts />} />
        <Route path="/accounts/:id" element={<AccountDetail />} />
        <Route path="/portfolio" element={<Portfolio />} />
        <Route path="/categories" element={<Categories />} />
        <Route path="/budgets" element={<Budgets />} />
        <Route path="/tags" element={<Tags />} />
        <Route path="/splits" element={<Splits />} />
        <Route path="/upload" element={<Upload />} />
        <Route path="/upload/statement/:id" element={<StatementImport />} />
        <Route path="/upload/statements/batch/:batchId" element={<StatementBatch />} />
        <Route path="/review" element={<Review />} />
        <Route path="/processing" element={<Processing />} />
        <Route path="/inbox" element={<Inbox />} />
        <Route path="/inbox/connect" element={<ConnectEmail />} />
        <Route path="/inbox/import" element={<Navigate to="/sync#mail" replace />} />
        <Route path="/sync" element={<Sync />} />
        <Route path="/inbox/:id" element={<InboxMessage />} />
        <Route path="/more" element={<More />} />
        <Route path="/settings" element={<Settings />} />
        <Route
          path="/admin/users"
          element={
            <RequireAdmin>
              <AdminUsers />
            </RequireAdmin>
          }
        />
      </Route>

      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  )
}
