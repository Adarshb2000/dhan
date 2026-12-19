// Small helpers for showing mail in the UI.
export function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

// The transport line of the message view, or '' when unknown (null: not received over SMTP, or older mail).
export function transportNote(tls) {
  if (!tls) return ''
  if (tls === 'none') return 'Arrived unencrypted (the sending server did not use TLS)'
  return `Arrived encrypted (${tls.replace(/^TLSv/, 'TLS ')})`
}

export function formatWhen(iso) {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })
}

// Where the status chip should lead, from the API's outcome object. Returns a path or null.
export function outcomeLink(outcome) {
  if (!outcome) return null
  if (outcome.needs_password) return '/review'
  if (outcome.unlinked_reason === 'card_statement_notice' || outcome.unlinked_reason === 'upcoming_debit_notice') return null // a swept one links its discarded transaction
  const txn = outcome.linked_transaction_id || outcome.matched_transaction_id
  if (txn) return `/transactions/${txn}`
  if (outcome.holding_import_ids?.length) return '/portfolio'
  if (outcome.unlinked_reason) return '/review'
  return null
}

// navigator.clipboard exists only on HTTPS and localhost; a server reached by plain HTTP on the home network needs this.
function copyWithSelection(text) {
  const opener = document.activeElement
  const area = document.createElement('textarea')
  area.value = text
  area.readOnly = true
  area.style.position = 'fixed'
  area.style.opacity = '0'
  document.body.appendChild(area)
  area.select()
  try {
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    area.remove()
    opener?.focus?.({ preventScroll: true })
  }
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return copyWithSelection(text)
  }
}
