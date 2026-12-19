import { useState } from 'react'
import { requestPassword } from '../../api/auth.js'
import RequestModal from './RequestModal.jsx'

export default function PasswordRequestModal({ onClose }) {
  const [identifier, setIdentifier] = useState('')
  return (
    <RequestModal
      title="Forgot password"
      intro="An admin resets it and sends a temporary password to the email address on your account."
      submitLabel="Ask for a new password"
      send={() => requestPassword(identifier)}
      onClose={onClose}
    >
      <p className="form-warning">
        <strong>A reset permanently locks every email stored in your Inbox.</strong> Nobody can open them again, not even an
        admin. Your accounts and transactions stay.
      </p>
      <div className="form-field">
        <label htmlFor="pr-identifier">Username or email</label>
        <input
          id="pr-identifier"
          value={identifier}
          onChange={(e) => setIdentifier(e.target.value)}
          required
          maxLength={255}
          autoComplete="username"
          autoCapitalize="none"
          autoCorrect="off"
          spellCheck={false}
          autoFocus
        />
      </div>
    </RequestModal>
  )
}
