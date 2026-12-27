import { useCallback, useEffect, useState } from 'react'
import { createUser, deleteUser, listPendingLinks, listUsers, resetUserPassword, sendPasswordLink, updateUser } from '../api/admin.js'
import AccessRequests from '../components/admin/AccessRequests.jsx'
import LinkNotice from '../components/admin/LinkNotice.jsx'
import { useAuth } from '../context/AuthContext.jsx'
import { useToast } from '../context/ToastContext.jsx'
import { formatWhen } from '../mail/format.js'
import { generatePassword } from '../utils/password.js'
import '../components/settings/Settings.css'
import './AdminUsers.css'

const EMPTY_FORM = { username: '', name: '', email: '', password: '', is_admin: false }

export default function AdminUsers() {
  const { user: me, emailEnabled } = useAuth()
  const toast = useToast()
  const [users, setUsers] = useState(null)
  const [form, setForm] = useState(EMPTY_FORM)
  const [creating, setCreating] = useState(false)
  // Which row has an inline panel open: { id, kind: 'reset' | 'delete' }, plus its input.
  const [panel, setPanel] = useState(null)
  const [panelValue, setPanelValue] = useState('')
  const [busyId, setBusyId] = useState(null)
  // A generated password stays visible so the admin can pass it on.
  const [shown, setShown] = useState(null)
  // What happened to an emailed link (see LinkNotice), and which users have one that still works.
  const [notice, setNotice] = useState(null)
  const [links, setLinks] = useState({})
  // The reset panel: send a link by email instead of typing a password.
  const [panelEmail, setPanelEmail] = useState(false)

  const load = useCallback(async () => {
    try {
      setUsers(await listUsers())
    } catch (err) {
      toast.fromError(err, 'Could not load users.')
      setUsers([])
    }
    if (emailEnabled) {
      try {
        setLinks(Object.fromEntries((await listPendingLinks()).map((l) => [l.user_id, l])))
      } catch {
        setLinks({})
      }
    }
  }, [toast, emailEnabled])

  useEffect(() => {
    load()
  }, [load])

  function setField(field) {
    return (e) => setForm((f) => ({ ...f, [field]: e.target.type === 'checkbox' ? e.target.checked : e.target.value }))
  }

  async function handleCreate(e) {
    e.preventDefault()
    setCreating(true)
    try {
      const created = await createUser({ ...form, email: form.email || null })
      toast.success(`Created ${created.username}`)
      setShown({ username: created.username, password: form.password })
      setForm(EMPTY_FORM)
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not create user.')
    } finally {
      setCreating(false)
    }
  }

  async function patch(u, payload, message) {
    setBusyId(u.id)
    try {
      await updateUser(u.id, payload)
      toast.success(message)
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not update user.')
    } finally {
      setBusyId(null)
    }
  }

  function openPanel(u, kind) {
    setPanel({ id: u.id, kind })
    setPanelValue('')
    setPanelEmail(kind === 'reset' && emailEnabled && Boolean(u.email))
  }

  function noticeOf(u, purpose, out) {
    return {
      userId: u.id,
      username: u.username,
      name: u.name,
      email: u.email,
      purpose,
      emailed: out.emailed,
      error: out.email_error,
      link: out.link,
    }
  }

  async function sendAgain(u) {
    setBusyId(u.id)
    try {
      const out = await sendPasswordLink(u.id, links[u.id]?.purpose)
      if (out.emailed) toast.success(`Link sent again to ${u.email}`)
      else setNotice(noticeOf(u, out.purpose, out))
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not send the link.')
    } finally {
      setBusyId(null)
    }
  }

  async function submitReset(u) {
    setBusyId(u.id)
    try {
      if (panelEmail) {
        const out = await resetUserPassword(u.id, { sendEmail: true })
        setNotice(noticeOf(u, 'reset', out))
      } else {
        await resetUserPassword(u.id, { password: panelValue })
        setShown({ username: u.username, password: panelValue })
      }
      setPanel(null)
      toast.success(`Password reset for ${u.username}`)
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not reset password.')
    } finally {
      setBusyId(null)
    }
  }

  async function submitDelete(u) {
    setBusyId(u.id)
    try {
      await deleteUser(u.id, panelValue)
      setPanel(null)
      toast.success(`Deleted ${u.username}`)
      await load()
    } catch (err) {
      toast.fromError(err, 'Could not delete user.')
    } finally {
      setBusyId(null)
    }
  }

  return (
    <div className="page-container settings-page">
      <h1 className="page-title">Users</h1>

      {shown && (
        <section className="settings-card glass admin-shown" role="status">
          <p>
            Temporary password for <strong>{shown.username}</strong> (shown once; they must change it at first login):
          </p>
          <code className="admin-code">{shown.password}</code>
          <button type="button" className="btn btn-secondary" onClick={() => setShown(null)}>
            Dismiss
          </button>
        </section>
      )}

      {notice && <LinkNotice notice={notice} onChange={setNotice} onClose={() => setNotice(null)} />}

      <AccessRequests onHandled={load} />

      <section className="settings-section" aria-label="Create user">
        <h2 className="section-head__title settings-section__title">Create user</h2>
        <div className="settings-card card">
        <form onSubmit={handleCreate} className="settings-form">
          <div className="form-field">
            <label htmlFor="au-username">Username</label>
            <input id="au-username" value={form.username} onChange={setField('username')} required minLength={3} maxLength={32} pattern="[A-Za-z0-9][A-Za-z0-9._\-]{2,31}" autoCapitalize="none" spellCheck={false} />
          </div>
          <div className="form-field">
            <label htmlFor="au-name">Name</label>
            <input id="au-name" value={form.name} onChange={setField('name')} required maxLength={100} />
          </div>
          <div className="form-field">
            <label htmlFor="au-email">Email (optional)</label>
            <input id="au-email" type="email" value={form.email} onChange={setField('email')} />
          </div>
          <div className="form-field">
            <label htmlFor="au-password">Temporary password (min 8 characters)</label>
            <div className="admin-inline">
              <input id="au-password" value={form.password} onChange={setField('password')} required minLength={8} maxLength={128} autoComplete="off" />
              <button type="button" className="btn btn-secondary" onClick={() => setForm((f) => ({ ...f, password: generatePassword() }))}>
                Generate
              </button>
            </div>
          </div>
          <label className="admin-check">
            <input type="checkbox" checked={form.is_admin} onChange={setField('is_admin')} /> Admin
          </label>
          <button type="submit" className="btn btn-primary" disabled={creating}>
            {creating ? 'Creating…' : 'Create user'}
          </button>
        </form>
        </div>
      </section>

      <section className="settings-section" aria-label="All users">
        <h2 className="section-head__title settings-section__title">All users</h2>
        <div className="settings-card card">
        {users === null ? (
          <p className="settings-hint">Loading…</p>
        ) : (
          <ul className="admin-list">
            {users.map((u) => {
              const isSelf = u.id === me?.id
              const open = panel?.id === u.id ? panel.kind : null
              return (
                <li key={u.id} className="admin-user">
                  <div className="admin-user__head">
                    <div className="admin-user__who">
                      <strong>{u.username}</strong>
                      <span className="settings-hint">{u.name}{u.email ? ` · ${u.email}` : ''}</span>
                    </div>
                    <div className="admin-badges">
                      {u.is_admin && <span className="admin-badge">admin</span>}
                      {u.disabled && <span className="admin-badge admin-badge--negative">disabled</span>}
                      {u.must_change_password && <span className="admin-badge admin-badge--warn">temp password</span>}
                      {isSelf && <span className="admin-badge">you</span>}
                    </div>
                  </div>

                  {links[u.id] && (
                    <p className="settings-hint">
                      Link open until {formatWhen(links[u.id].link_until)}.{' '}
                      <button type="button" className="link-btn" disabled={busyId === u.id} onClick={() => sendAgain(u)}>
                        Send again
                      </button>
                    </p>
                  )}

                  <div className="admin-actions">
                    <button type="button" className="btn btn-secondary" disabled={busyId === u.id} onClick={() => patch(u, { is_admin: !u.is_admin }, u.is_admin ? `${u.username} is no longer admin` : `${u.username} is now admin`)}>
                      {u.is_admin ? 'Remove admin' : 'Make admin'}
                    </button>
                    {!isSelf && (
                      <button type="button" className="btn btn-secondary" disabled={busyId === u.id} onClick={() => patch(u, { disabled: !u.disabled }, u.disabled ? `${u.username} enabled` : `${u.username} disabled`)}>
                        {u.disabled ? 'Enable' : 'Disable'}
                      </button>
                    )}
                    <button type="button" className="btn btn-secondary" onClick={() => openPanel(u, 'reset')}>
                      Reset password
                    </button>
                    {!isSelf && (
                      <button type="button" className="btn btn-secondary admin-danger" onClick={() => openPanel(u, 'delete')}>
                        Delete
                      </button>
                    )}
                  </div>

                  {open === 'reset' && (
                    <div className="admin-panel">
                      <p className="form-warning">
                        <strong>A reset permanently locks every email stored in {u.username}’s Inbox</strong> and signs them
                        out. Their accounts and transactions stay.
                      </p>
                      {emailEnabled && u.email && (
                        <label className="admin-check">
                          <input type="checkbox" checked={panelEmail} onChange={(e) => setPanelEmail(e.target.checked)} />{' '}
                          Email {u.email} a link to choose a password (no password is shown)
                        </label>
                      )}
                      {!panelEmail && (
                        <>
                          <label htmlFor={`rp-${u.id}`}>New temporary password</label>
                          <div className="admin-inline">
                            <input id={`rp-${u.id}`} value={panelValue} onChange={(e) => setPanelValue(e.target.value)} minLength={8} maxLength={128} autoComplete="off" />
                            <button type="button" className="btn btn-secondary" onClick={() => setPanelValue(generatePassword())}>
                              Generate
                            </button>
                          </div>
                        </>
                      )}
                      <div className="admin-inline">
                        <button type="button" className="btn btn-primary" disabled={busyId === u.id || (!panelEmail && panelValue.length < 8)} onClick={() => submitReset(u)}>
                          Reset
                        </button>
                        <button type="button" className="btn btn-secondary" onClick={() => setPanel(null)}>
                          Cancel
                        </button>
                      </div>
                    </div>
                  )}

                  {open === 'delete' && (
                    <div className="admin-panel">
                      <p className="settings-hint">
                        This permanently deletes {u.username} and all their data. Type the username to confirm.
                      </p>
                      <input aria-label={`Type ${u.username} to confirm`} value={panelValue} onChange={(e) => setPanelValue(e.target.value)} autoCapitalize="none" spellCheck={false} />
                      <div className="admin-inline">
                        <button type="button" className="btn btn-danger btn-danger--solid" disabled={busyId === u.id || panelValue.trim().toLowerCase() !== u.username} onClick={() => submitDelete(u)}>
                          Delete user
                        </button>
                        <button type="button" className="btn btn-secondary" onClick={() => setPanel(null)}>
                          Cancel
                        </button>
                      </div>
                    </div>
                  )}
                </li>
              )
            })}
          </ul>
        )}
        </div>
      </section>
    </div>
  )
}
