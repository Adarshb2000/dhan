# Phase 8: Dashboard, Analytics & PWA Polish

> Context needed: `00-architecture.md`, `01-database-schema.md`. Builds on all prior phases — this is the "everything comes together" view.

**Goal**: Beautiful dashboard with spending insights, budget progress, category breakdowns. PWA optimization. Final polish.

## Backend

1. **Dashboard Endpoints** — `app/dashboard/`:
   - `GET /dashboard/summary?period=monthly` — overview stats:
     - Total spent this period (net of splits — from `component_net_amounts`)
     - Total income this period
     - Net cash flow
     - Comparison vs previous period (% change)
   - `GET /dashboard/spending-by-category?from=&to=` — category breakdown (for charts), net of splits
   - `GET /dashboard/spending-trend?months=6` — monthly totals for trend chart
   - `GET /dashboard/budget-progress` — all active budgets with current spending
   - `GET /dashboard/recent` — last 10 transactions
   - `GET /dashboard/account-balances` — all accounts with balances (from the compute-on-read function, Phase 2)
   - `GET /dashboard/top-merchants?from=&to=&limit=5` — most frequent merchants

## Frontend

2. **Dashboard Page** — `DashboardPage.jsx`:
   - **Hero Section**: total spent this month (large animated number), comparison vs last month
   - **Account Summary Strip**: horizontal scroll of account cards with balances
   - **Spending Trend**: line/area chart (last 6 months) using Recharts
   - **Category Breakdown**: donut/pie chart of top categories
   - **Budget Progress**: horizontal progress bars for each active budget with color coding
   - **Recent Transactions**: last 5-10 transactions with quick-tap to detail
   - **Quick Actions**: floating action button → Add Transaction, Upload Receipt, Quick SMS

3. **Charts & Visualization**:
   - Recharts (lightweight, React-native feel)
   - Animated chart transitions
   - Touch-friendly: tap segments for details
   - Color palette consistent with dark theme

4. **PWA Optimization**:
   - `manifest.json` — name, icons (multiple sizes), theme_color, background_color, display: standalone
   - Service worker: cache-first for static assets, network-first for API
   - Offline indicator banner
   - Install prompt handling
   - iOS-specific meta tags (`apple-mobile-web-app-capable`, `status-bar-style`)

5. **Final Polish**:
   - Page transition animations (slide left/right based on navigation direction)
   - Pull-to-refresh on list pages
   - Gesture handling: swipe to edit/delete on list items
   - Empty state illustrations for each page
   - Onboarding flow (first login: quick tour of features)
   - Settings page: change currency, change password, export data placeholder, manage profile (name, DOB)
   - Error boundaries with friendly error pages
   - Loading states throughout (skeleton screens, not spinners)
   - Toast notifications for actions (saved, deleted, etc.)

6. **Nginx Config** — `nginx.conf`:
   - Reverse proxy: `/api/*` → backend:8000, `/` → frontend:3000
   - SSL termination (placeholder for Let's Encrypt)
   - Gzip compression
   - Static file caching headers

## Deliverable

- Beautiful, data-rich dashboard, all totals net of splits and always computed fresh
- Interactive charts with spending trends and breakdowns
- Budget progress visualization
- Fully functional PWA (installable, cached)
- Polished animations and transitions
- Settings and profile management
- Production-ready nginx configuration

**This is the end of V1.** Phase 9 (Casino) is V2 — see `phase-9-casino.md`.
