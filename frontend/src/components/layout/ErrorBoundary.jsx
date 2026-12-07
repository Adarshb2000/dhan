import { Component } from 'react'
import './Shell.css'

// Layout-level boundary: a render crash in any page shows a friendly screen
// instead of a blank app. AppShell keys it by pathname so navigating away
// resets it.
export default class ErrorBoundary extends Component {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  componentDidCatch(error, info) {
    console.error('Page crashed:', error, info?.componentStack)
  }

  render() {
    if (!this.state.failed) return this.props.children
    return (
      <div className="page-container error-page" role="alert">
        <div className="glass error-page__card">
          <h1 className="error-page__title">Something went wrong</h1>
          <p className="error-page__hint">
            This screen hit an unexpected problem. Your data is safe. Reloading usually fixes it.
          </p>
          <button type="button" className="btn btn-primary" onClick={() => window.location.reload()}>
            Reload
          </button>
        </div>
      </div>
    )
  }
}
