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
