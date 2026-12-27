// The mail an admin sends after creating an account or resetting a password. `result` is what the server returned:
// { username, name, email, password } or, when an emailed link could not be sent, { username, name, email, link }.
// `kind` is the request's kind.
export function handoffMail(kind, result, site) {
  const isNew = kind === 'access'
  const subject = isNew ? 'Your Paisa account' : 'Your new Paisa password'
  const lines = [
    `Hello ${result.name},`,
    '',
    isNew ? 'Your Paisa account is ready.' : 'Your Paisa password was reset.',
    '',
    `Site: ${site}`,
    `Username: ${result.username}`,
    ...(result.link
      ? ['', 'Open this link to choose your password. It works once, for 24 hours:', result.link]
      : [
          `Temporary password: ${result.password}`,
          '',
          isNew ? 'You will choose a new password at first sign-in.' : 'You will choose a new password when you sign in.',
        ]),
  ]
  return { to: result.email, subject, body: lines.join('\n'), href: result.email && mailtoHref(result.email, subject, lines) }
}

// Every part is encoded, so nothing in an address can start a header ("?", "&") or add a recipient (",").
function mailtoHref(address, subject, lines) {
  const at = address.lastIndexOf('@')
  const to = `${encodeURIComponent(address.slice(0, at))}@${encodeURIComponent(address.slice(at + 1))}`
  return `mailto:${to}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(lines.join('\r\n'))}`
}
