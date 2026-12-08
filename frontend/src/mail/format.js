// Small helpers for showing mail in the UI.
export function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

export function formatWhen(iso) {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })
}

// Where the status chip should lead, from the API's outcome object. Returns a path or null.
export function outcomeLink(outcome) {
  if (!outcome) return null
  if (outcome.needs_password) return '/review'
  const txn = outcome.linked_transaction_id || outcome.matched_transaction_id
  if (txn) return `/transactions/${txn}`
  if (outcome.holding_import_ids?.length) return '/portfolio'
  if (outcome.unlinked_reason) return '/review'
  return null
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}
