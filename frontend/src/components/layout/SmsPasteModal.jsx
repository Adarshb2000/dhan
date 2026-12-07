import { useState } from 'react'
import { enqueueSms } from '../../api/ai.js'
import Modal from '../ui/Modal.jsx'
import { useToast } from '../../context/ToastContext.jsx'
import { useReviewCount } from '../../context/ReviewCountContext.jsx'
import './Shell.css'

export default function SmsPasteModal({ onClose }) {
  const toast = useToast()
  const { refresh } = useReviewCount()
  const [sender, setSender] = useState('')
  const [body, setBody] = useState('')
  const [busy, setBusy] = useState(false)

  async function submit(e) {
    e.preventDefault()
    setBusy(true)
    try {
      await enqueueSms({ sender: sender.trim() || 'SMS', body: body.trim() })
      toast.success('SMS queued. It will appear in Review once parsed.')
      refresh()
      onClose()
    } catch (err) {
      toast.fromError(err, 'Could not queue the SMS.')
      setBusy(false)
    }
  }

  return (
    <Modal title="Paste SMS" onClose={onClose}>
      <form className="sms-form" onSubmit={submit}>
        <div className="form-field">
          <label htmlFor="sms-sender">Sender (optional)</label>
          <input id="sms-sender" value={sender} maxLength={100} onChange={(e) => setSender(e.target.value)} placeholder="e.g. HDFCBK" />
        </div>
        <div className="form-field">
          <label htmlFor="sms-body">Message</label>
          <textarea id="sms-body" value={body} maxLength={5000} onChange={(e) => setBody(e.target.value)} required />
        </div>
        <button type="submit" className="btn btn-primary btn-block" disabled={busy || !body.trim()}>
          {busy ? 'Sending…' : 'Send for parsing'}
        </button>
      </form>
    </Modal>
  )
}
