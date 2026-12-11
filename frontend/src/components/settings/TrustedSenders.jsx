import { useCallback, useEffect, useState } from 'react'
import { listTrustedSenders, stopTrusting } from '../../api/trusted.js'
import { useToast } from '../../context/ToastContext.jsx'
import { formatDate } from '../../utils/format.js'

// What Paisa has learned about who sends messages the model reads. A sender is shown by its SMS ID or its mail
// domain; the mail address is never kept.
export default function TrustedSenders() {
  const toast = useToast()
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')

  const load = useCallback(async () => {
    try {
      setData(await listTrustedSenders())
      setError('')
    } catch {
      setError('Could not load your trusted senders.')
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  async function stop(sender) {
    setBusy(sender.id)
    try {
      await stopTrusting(sender.id)
      toast.success(`Stopped trusting ${sender.label}`)
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not stop trusting this sender.')
    } finally {
      setBusy('')
    }
  }

  return (
    <div className="settings-form">
      {data && <p className="settings-hint">{data.rule}</p>}
      {error && <div className="form-error">{error}</div>}
      {data && data.senders.length === 0 && <p className="settings-hint">No senders yet. They appear as you approve messages.</p>}
      {data && data.senders.length > 0 && (
        <ul className="secret-list">
          {data.senders.map((s) => (
            <li key={s.id} className="settings-row">
              <span className="trusted-sender">
                <strong className="trusted-sender__label">{s.label}</strong>
                <span className="settings-hint">
                  {s.kind === 'mail' ? 'Email' : 'SMS'} · {s.clean_approvals} approved with no change
                  {s.trusted ? ` · trusted since ${formatDate(s.trusted_at)}` : ` · trusted after ${data.trust_after}`}
                </span>
              </span>
              <button type="button" className="btn btn-secondary btn-sm" disabled={busy === s.id} onClick={() => stop(s)}>
                {s.trusted ? 'Stop trusting' : 'Reset'}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
