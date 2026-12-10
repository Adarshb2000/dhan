# Phase 21: Themes and full UI redesign

## Why

On 2026-12-10 the owner said the current UI works but "isn't pleasing at all", and asked for a style dropdown.

Owner decisions:

- **Scope.** A full app pass. Every page and component is restyled, not only the colours.
- **Themes.** There are five themes, chosen from a dropdown in Settings. **Ledger is the default** for new users and for existing users who never chose one.
- **Design skills.** No third-party design skills are installed. Their principles are applied directly: a clear type scale, restraint, hierarchy through spacing, accessible contrast, and real states for empty, loading and error.
- **Release.** This phase ships after v1.8.0, as its own release.

## Principles

- **One layout, many looks.** All themes share one redesigned layout and component structure. A theme changes only tokens:
  - colours
  - fonts
  - type scale
  - corner radius
  - borders
  - shadows
  - surface treatment
  - motion
- A theme never changes markup, layout or behaviour. Exception: a theme may hide a purely decorative layer through a token. An example is `--surface-blur: 0` in Swiss.
- **Light and dark for every theme.** Each theme has a light and a dark variant. The user picks Light, Dark or System, and System follows `prefers-color-scheme` live.
- **No hard-coded colours** outside the token files, except in the icon SVG and the PWA manifest.
- **Contrast.** Body text and amounts meet WCAG AA (4.5:1) on their surface, in every theme and mode. Large text and icons meet 3:1. Income and expense amounts are never told apart by colour alone: they also get a sign, + or −.
- **No new runtime dependencies.** Fonts are vendored files, not npm packages.

## 21.1 Token layer and theme engine

- **Token files.** Split tokens out of `src/index.css` into `src/styles/tokens/`:
  - `base.css` holds the spacing and layout tokens shared by every theme.
  - Each theme has one file, for example `ledger.css`. It defines `:root[data-theme-name='ledger'][data-mode='light']` and `[data-mode='dark']`.
- **Token set.** Define one named set and use it everywhere. Rename the existing tokens where needed and update every use; no aliases are kept.
  - Surfaces: `--surface-0..3`, `--surface-blur`
  - Text: `--text-1..3`
  - Accent: `--accent`, `--accent-contrast`, `--accent-soft`
  - Semantic: `--positive`, `--negative`, `--warning`, `--info`
  - Borders: `--border-1`, `--border-2`
  - Radius: `--radius-sm|md|lg|pill`
  - Shadows: `--shadow-1..3`
  - Fonts: `--font-body`, `--font-display`, `--font-num` (a tabular-figure font or feature)
  - Type: `--fs-xs..3xl`, `--fw-regular|medium|bold`
  - Motion: `--ease`, `--dur-fast|base`
  - Charts: `--chart-1..8`, `--chart-other`, `--chart-grid`
  - `--focus-ring`
- **Hard-coded colours.** Replace all 134 hard-coded colours in components with tokens, along with the 11 glass and gradient spots. Category colours that users pick stay as data, but text drawn on them uses a computed readable colour.
- **Charts.** Recharts components read their colours from the tokens. Use one helper, `useChartColors()`, that reads computed styles and re-reads them when the theme or mode changes.
- **Theme engine.** Replace `ThemeContext` with this:
  - It holds `{name, mode}`. `mode` is `light`, `dark` or `system`.
  - It sets `data-theme-name` and `data-mode` on `<html>`. For `system`, it resolves the mode with a `matchMedia` listener.
  - It updates `<meta name="theme-color">` from `--surface-0`.
  - An inline script in `index.html` applies the cached choice from localStorage before React mounts, so the page never flashes the wrong theme.
- **Saving the choice.**
  - Migration 0014 adds nullable `users.theme_name varchar(16)` and `users.theme_mode varchar(8)`.
  - `PATCH /auth/me` accepts both, validated against the allowed lists. `UserOut` returns them.
  - On sign-in the server value wins and refreshes the local cache.
  - When the server has no value, Ledger and System apply.
  - The old `paisa_theme` localStorage key maps once to Classic: `dark` becomes Classic dark and `light` becomes Classic light. This applies only when the server has no choice yet, so existing users keep the look they had until they change it. Then the key is removed.
- **Settings.** An "Appearance" section with:
  - a Theme dropdown, where each option shows a small swatch preview
  - a Light / Dark / System segmented control
  - Changes apply instantly.
- **Fonts.**
  - Remove the Google Fonts links from `index.html`.
  - Vendor `woff2` files (OFL licensed, Latin and Latin-ext subsets only) under `frontend/src/assets/fonts/` with `@font-face` and `font-display: swap`. Add each font's licence file.
  - Only the active theme's fonts may load. Achieve this by declaring `@font-face` rules per theme, so the browser fetches only the faces that are used.
  - The Devanagari ₹ sign must render in every font. Check it.
  - Total vendored font weight must stay under 600 KB.

## 21.2 The five themes

Each theme lists its intent and its key tokens. The implementer chooses exact values that meet the contrast rule and documents them in the token file.

1. **Ledger (default).** Paper and ink.
   - Light: warm off-white paper, near-black ink, one deep green accent. Dark: deep warm charcoal with cream ink.
   - Fonts: a serif display font for headings and big amounts (Source Serif 4), a humanist sans for the body (IBM Plex Sans), and tabular figures for numbers (IBM Plex Mono or Plex Sans `tnum`).
   - Hairline 1 px rules instead of shadows. Small radius (4 to 6 px). No blur.
2. **Fintech.** Near-black with one bold signature colour (electric lime or violet).
   - Fonts: a heavy grotesk display font (Inter Tight or Space Grotesk) with Inter for the body.
   - Big numbers. Medium radius. Soft elevation in light mode.
3. **Swiss.** A strict grid, neutral greys and a single red accent.
   - Font: Inter or a neo-grotesk, set tight.
   - No shadows, no blur. Radius 0 to 2 px. Strong type hierarchy.
4. **Soft.** Rounded and friendly.
   - Large radius (16 to 24 px) and pastel surfaces in light mode. Muted pastels on slate in dark mode.
   - Font: a rounded sans (Nunito or Manrope).
   - Gentle shadows.
5. **Classic.** Today's dark glass look, kept so nobody loses it. Cyan to purple gradient, Inter, blur.
   - It runs on the new token set and the redesigned layout.
   - Its light variant is today's light theme.

## 21.3 Full app redesign (shared layout)

Redesign the structure once, for all themes:

- **App shell.**
  - Phones: bottom navigation, refined, with a clear active state and safe-area padding.
  - At 1024 px and wider: a left sidebar replaces the bottom navigation, and content sits in a centred column of at most 1120 px. Today `--page-max-width` is 480 px everywhere, which wastes the desktop width.
  - Dashboard, Transactions and Portfolio use two columns on desktop where it helps.
- **Type scale and hierarchy.**
  - Each page has one clear page title.
  - Section headings sit above the cards, not inside them.
  - Amounts use `--font-num` with tabular figures, right-aligned in lists.
- **Components.** Restyle and unify these:
  - buttons (primary, secondary, ghost, danger), each with hover, active, focus-visible and disabled states
  - inputs, selects, segmented controls, chips and tags
  - cards and list rows
  - modals and sheets: a bottom sheet on phones, a centred dialog on desktop
  - toasts, empty states and skeletons
  Remove one-off styles that duplicate them.
- **Pages.** Every page in `src/pages` and every component folder gets a pass. Specific targets:
  - Dashboard: a hero balance or spend figure, then cards. The empty state uses the new illustration-free style.
  - Transactions: a dense, scannable list grouped by day, with sticky day headers.
  - Review and Processing: clear item cards with the primary action obvious.
  - Sync data, Settings, Accounts, Budgets (progress bars from tokens), Portfolio, Inbox, Auth and Setup pages.
- **Motion.** Use short transitions only (`--dur-fast`). Respect `prefers-reduced-motion`.
- **Accessibility.**
  - Focus-visible rings on every control.
  - Hit targets of at least 44 px.
  - Labels on icon buttons.
  - No horizontal overflow at 360 px.

## Verification

- **Tests.** The backend suite must pass, plus new tests for migration 0014, the theme fields on `PATCH /auth/me` (valid values, invalid values rejected, null clears) and `UserOut`.
- **Builds and checks.**
  - `npm run build` passes.
  - A script, `frontend/scripts/check-tokens.mjs`, fails on any hex, `rgb(` or `hsl(` colour literal outside `src/styles/tokens/`, apart from an explicit allowlist of files.
  - A contrast check script computes the AA ratios for the text and surface pairs of every theme and mode, from the token files, and fails below the thresholds.
- **Screenshots.** Using Playwright Chromium (never the owner's Chrome), against the dev stack with seeded data, capture every page in all 5 themes × light/dark at 390×844 and at 1440×900. Save them under the scratchpad, not the repo. The reviewer looks at a contact sheet for each theme.
- **First load.** With a cached Ledger dark choice, the first paint is Ledger dark. Check this with a screenshot taken at DOMContentLoaded.
- **Offline.** Fonts load with the network off once the PWA is installed. The service worker caches them.

## Out of scope

- Per-theme layouts.
- User-made custom themes and accent pickers.
- Changing the icon set.
- Renaming categories.
