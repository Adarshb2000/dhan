// One list of destinations for both the phone bottom bar and the desktop sidebar.
// `tabs` are the five phone tabs; `groups` are what the sidebar shows (the phone reaches them through More).
export const TABS = [
  { to: '/', label: 'Dashboard', icon: '▦' },
  { to: '/transactions', label: 'Transactions', icon: '⇄' },
  { to: '/accounts', label: 'Accounts', icon: '◫' },
  { to: '/portfolio', label: 'Portfolio', icon: '↗' },
  { to: '/more', label: 'More', icon: '⋯' },
]

export const SIDEBAR_GROUPS = [
  {
    label: 'Overview',
    items: [
      { to: '/', label: 'Dashboard', icon: '▦', end: true },
      { to: '/transactions', label: 'Transactions', icon: '⇄' },
      { to: '/accounts', label: 'Accounts', icon: '◫' },
      { to: '/portfolio', label: 'Portfolio', icon: '↗' },
    ],
  },
  {
    label: 'Plan',
    items: [
      { to: '/budgets', label: 'Budgets', icon: '◔' },
      { to: '/categories', label: 'Categories', icon: '☰' },
      { to: '/tags', label: 'Tags', icon: '#' },
      { to: '/splits', label: 'Splits', icon: '÷' },
    ],
  },
  {
    label: 'Intake',
    items: [
      { to: '/review', label: 'Review', icon: '✓', badge: 'review' },
      { to: '/processing', label: 'Processing', icon: '◌' },
      { to: '/upload', label: 'Upload receipt', icon: '⇪' },
      { to: '/inbox', label: 'Inbox', icon: '✉' },
      { to: '/sync', label: 'Sync data', icon: '⟳' },
    ],
  },
  {
    label: 'Account',
    items: [
      { to: '/settings', label: 'Settings', icon: '⚙' },
      { to: '/admin/users', label: 'Manage users', icon: '☺', admin: true, badge: 'requests' },
    ],
  },
]
