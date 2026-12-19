import { useState } from 'react'
import { requestAccess } from '../../api/auth.js'
import RequestModal from './RequestModal.jsx'

export default function AccessRequestModal({ onClose }) {
  const [form, setForm] = useState({ name: '', email: '', message: '' })

  function update(field) {
    return (e) => setForm((f) => ({ ...f, [field]: e.target.value }))
  }

  return (
    <RequestModal
      title="Request access"
      intro="An admin of this server creates the account and sends you the sign-in details by email."
      submitLabel="Send request"
      send={() => requestAccess(form)}
      onClose={onClose}
    >
      <div className="form-field">
        <label htmlFor="ar-name">Name</label>
        <input id="ar-name" value={form.name} onChange={update('name')} required maxLength={100} autoComplete="name" autoFocus />
      </div>
      <div className="form-field">
        <label htmlFor="ar-email">Email</label>
        <input id="ar-email" type="email" value={form.email} onChange={update('email')} required maxLength={254} autoComplete="email" />
      </div>
      <div className="form-field">
        <label htmlFor="ar-message">Message (optional)</label>
        <textarea id="ar-message" rows={3} value={form.message} onChange={update('message')} maxLength={500} />
      </div>
    </RequestModal>
  )
}
