import { useState } from 'react'
import Modal from '../ui/Modal.jsx'

// A short public form in a dialog. `send` returns the server's answer, which takes the form's place.
export default function RequestModal({ title, intro, submitLabel, send, onClose, children }) {
  const [answer, setAnswer] = useState('')
  const [error, setError] = useState('')
  const [sending, setSending] = useState(false)

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    setSending(true)
    try {
      setAnswer(await send())
    } catch (err) {
      const detail = err.response?.data?.detail
      setError(typeof detail === 'string' ? detail : 'Could not send the request. Check the fields and try again.')
    } finally {
      setSending(false)
    }
  }

  return (
    <Modal title={title} onClose={onClose}>
      {answer ? (
        <div className="request-form">
          <p role="status">{answer}</p>
          <button type="button" className="btn btn-primary btn-block" autoFocus onClick={onClose}>
            Done
          </button>
        </div>
      ) : (
        <form className="request-form" onSubmit={handleSubmit}>
          <p className="request-form__intro">{intro}</p>
          {error && (
            <div className="form-error" role="alert">
              {error}
            </div>
          )}
          {children}
          <button type="submit" className="btn btn-primary btn-block" disabled={sending}>
            {sending ? 'Sending…' : submitLabel}
          </button>
        </form>
      )}
    </Modal>
  )
}
