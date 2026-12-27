import { useCallback, useEffect, useState } from 'react'
import { getMailKey } from '../../api/mail.js'
import {
  listPasskeys,
  passkeyRegisterOptions,
  passkeyRegisterVerify,
  removePasskey,
  renamePasskey,
} from '../../api/passkeys.js'
import { useToast } from '../../context/ToastContext.jsx'
import { mailCryptoSupported, passkeyKek, wrapForPasskey } from '../../crypto/mailCrypto.js'
import { createPasskey, passkeysSupported } from '../../crypto/passkeys.js'
import { formatDate } from '../../utils/format.js'

function errorText(err, fallback) {
  const status = err.response?.status
  if (status === 403) return 'That password is not right.'
  if (status === 429) return 'Too many wrong tries. Wait a while and try again.'
  if (err?.name === 'NotAllowedError') return 'The passkey was not made. Try again.'
  if (err?.name === 'InvalidStateError') return 'This device already has a passkey for Paisa.'
  const detail = err.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

// Settings: the passkeys of this account. Adding and removing ask for the password again. A passkey that supports the
// WebAuthn PRF extension also opens the Inbox ("Opens your Inbox"); others only sign in.
export default function Passkeys() {
  const toast = useToast()
  const [list, setList] = useState(null)
  const [error, setError] = useState('')
  const [password, setPassword] = useState('')
  const [name, setName] = useState('')
  const [busy, setBusy] = useState('')
  const [renaming, setRenaming] = useState(null)
  const [newName, setNewName] = useState('')

  const load = useCallback(async () => {
    try {
      setList(await listPasskeys())
      setError('')
    } catch {
      setError('Could not load your passkeys.')
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  if (!passkeysSupported()) {
    return <p className="settings-hint">This browser cannot use passkeys.</p>
  }

  async function add(e) {
    e.preventDefault()
    setBusy('add')
    setError('')
    try {
      const { options, prf_salt: prfSalt } = await passkeyRegisterOptions(password)
      // The mail key, opened with the password for this one wrap. It never leaves this tab.
      let bundle = null
      try {
        if (await mailCryptoSupported()) bundle = await getMailKey()
      } catch {
        bundle = null
      }
      const { credential, prf } = await createPasskey(options)
      let wrap = {}
      if (prf && bundle) {
        try {
          const kek = await passkeyKek(prf, prfSalt)
          wrap = { mail_key_id: bundle.key_id, mail_key_wrapped: await wrapForPasskey(kek, bundle, password) }
        } catch {
          wrap = {} // sign-in only
        }
      }
      const made = await passkeyRegisterVerify({ credential, name: name.trim() || undefined, ...wrap })
      setPassword('')
      setName('')
      toast.success(made.opens_inbox ? 'Passkey added. It also opens your Inbox.' : 'Passkey added. It signs you in only.')
      await load()
    } catch (err) {
      setError(errorText(err, 'Could not add the passkey.'))
    } finally {
      setBusy('')
    }
  }

  async function rename(p) {
    setBusy(p.id)
    try {
      await renamePasskey(p.id, newName)
      setRenaming(null)
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not rename the passkey.')
    } finally {
      setBusy('')
    }
  }

  async function remove(p) {
    setBusy(p.id)
    setError('')
    try {
      await removePasskey(p.id, password)
      setPassword('')
      toast.success('Passkey removed')
      await load()
    } catch (err) {
      setError(errorText(err, 'Could not remove the passkey.'))
    } finally {
      setBusy('')
    }
  }

  return (
    <div className="settings-form">
      <p className="settings-hint">
        A passkey signs you in with your fingerprint, face or device lock. Your password stays as the fallback.
      </p>
      {error && <div className="form-error">{error}</div>}
      {list && list.length === 0 && <p className="settings-hint">No passkeys yet.</p>}
      {list && list.length > 0 && (
        <ul className="secret-list">
          {list.map((p) => (
            <li key={p.id} className="settings-row passkey-row">
              {renaming === p.id ? (
                <form
                  className="passkey-rename"
                  onSubmit={(e) => {
                    e.preventDefault()
                    rename(p)
                  }}
                >
                  <input aria-label="Passkey name" value={newName} maxLength={60} required onChange={(e) => setNewName(e.target.value)} />
                  <button type="submit" className="btn btn-primary btn-sm" disabled={busy === p.id || !newName.trim()}>
                    Save
                  </button>
                  <button type="button" className="btn btn-secondary btn-sm" onClick={() => setRenaming(null)}>
                    Cancel
                  </button>
                </form>
              ) : (
                <>
                  <span className="passkey-info">
                    <strong>{p.name}</strong>
                    <span className="settings-hint">
                      {p.opens_inbox ? 'Opens your Inbox' : 'Sign-in only'} · added {formatDate(p.created_at)}
                      {p.last_used_at ? ` · last used ${formatDate(p.last_used_at)}` : ' · not used yet'}
                    </span>
                  </span>
                  <span className="passkey-actions">
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={() => {
                        setRenaming(p.id)
                        setNewName(p.name)
                      }}
                    >
                      Rename
                    </button>
                    <button type="button" className="btn btn-secondary btn-sm" disabled={busy === p.id || !password} onClick={() => remove(p)}>
                      Remove
                    </button>
                  </span>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
      <form onSubmit={add} className="settings-form">
        <div className="form-field">
          <label htmlFor="pk-name">Name (optional)</label>
          <input id="pk-name" value={name} maxLength={60} placeholder="e.g. My phone" onChange={(e) => setName(e.target.value)} />
        </div>
        <div className="form-field">
          <label htmlFor="pk-pw">Your password</label>
          <input id="pk-pw" type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} />
          <p className="settings-hint">Needed to add or remove a passkey.</p>
        </div>
        <button type="submit" className="btn btn-primary" disabled={busy === 'add' || !password}>
          {busy === 'add' ? 'Waiting for the passkey…' : 'Add a passkey'}
        </button>
      </form>
    </div>
  )
}
