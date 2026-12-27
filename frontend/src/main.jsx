import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import './styles/theme.css'
import './index.css'
import './styles/components.css'
import App from './App.jsx'
import { isStandalone } from './utils/pwa.js'
import { AuthProvider } from './context/AuthContext.jsx'
import { ThemeProvider } from './context/ThemeContext.jsx'
import ThemeSync from './context/ThemeSync.jsx'
import { ToastProvider } from './context/ToastContext.jsx'
import { PwaProvider } from './context/PwaContext.jsx'

if (isStandalone()) document.documentElement.classList.add('standalone')

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <BrowserRouter>
      <ThemeProvider>
        <PwaProvider>
          <ToastProvider>
            <AuthProvider>
              <ThemeSync />
              <App />
            </AuthProvider>
          </ToastProvider>
        </PwaProvider>
      </ThemeProvider>
    </BrowserRouter>
  </StrictMode>,
)

// PWA service worker — production builds only (keeps dev caching clean).
if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js').catch((err) => {
      console.error('Service worker registration failed:', err)
    })
  })
}
