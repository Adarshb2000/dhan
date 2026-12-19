import api from './client.js'

export async function listPending({ signal } = {}) {
  const { data } = await api.get('/review/pending', { signal })
  return data
}

export async function listAutoMerged(days = 30, { signal } = {}) {
  const { data } = await api.get('/review/auto-merged', { params: { days }, signal })
  return data
}

export async function getReviewCount({ signal } = {}) {
  const { data } = await api.get('/review/count', { signal })
  return data.pending
}

export async function approveTransaction(id) {
  const { data } = await api.post(`/review/transactions/${id}/approve`)
  return data
}

export async function discardTransaction(id) {
  const { data } = await api.post(`/review/transactions/${id}/discard`)
  return data
}

export async function editTransaction(id, payload) {
  const { data } = await api.post(`/review/transactions/${id}/edit`, payload)
  return data
}

export async function mergeTask(taskId) {
  const { data } = await api.post(`/review/tasks/${taskId}/merge`)
  return data
}

export async function unmergeTask(taskId) {
  const { data } = await api.post(`/review/tasks/${taskId}/unmerge`)
  return data
}

export async function dismissTask(taskId) {
  const { data } = await api.post(`/review/tasks/${taskId}/dismiss`)
  return data
}

// Phase 22.27: several mails and receipts of one purchase. The ids are every document the card listed (409 if that changed).
export async function samePurchase(taskId, taskIds) {
  await api.post(`/review/tasks/${taskId}/same-purchase`, { task_ids: taskIds })
}

export async function separateTask(taskId) {
  await api.post(`/review/tasks/${taskId}/separate`)
}

export async function createFromTask(taskId, accountId, overrides) {
  const body = { account_id: accountId }
  if (overrides && Object.keys(overrides).length) body.overrides = overrides
  const { data } = await api.post(`/review/tasks/${taskId}/create`, body)
  return data
}

// A possible duplicate (a pending transaction that looks like another one): the three answers.
export async function duplicateSame(txId) {
  const { data } = await api.post(`/review/duplicates/${txId}/same`)
  return data
}

export async function duplicateDifferent(txId) {
  const { data } = await api.post(`/review/duplicates/${txId}/different`)
  return data
}

export async function duplicateNotAPurchase(txId) {
  const { data } = await api.post(`/review/duplicates/${txId}/not-a-purchase`)
  return data
}

// The source documents behind a transaction, and undo of a merged copy.
export async function listEvidence(txId) {
  const { data } = await api.get(`/review/duplicates/evidence/${txId}`)
  return data
}

export async function undoDuplicate(evidenceId) {
  const { data } = await api.post(`/review/duplicates/${evidenceId}/undo`)
  return data
}

// Every waiting item that found no account is matched again from what was read; {matched} left Review.
export async function recheckReview() {
  const { data } = await api.post('/review/recheck')
  return data
}

// A possible transfer between the user's own accounts: pair, refuse, or (a card bill) say which card.
export async function transferPair(txId) {
  const { data } = await api.post(`/review/transfers/${txId}/pair`)
  return data
}

export async function transferNotATransfer(txId) {
  const { data } = await api.post(`/review/transfers/${txId}/not-a-transfer`)
  return data
}

export async function transferToCard(txId, cardAccountId) {
  const { data } = await api.post(`/review/transfers/${txId}/to-card`, { card_account_id: cardAccountId })
  return data
}

// "Paired as a transfer with ..." for the transaction detail, and its undo.
export async function getPairInfo(txId) {
  const { data } = await api.get(`/review/transfers/${txId}`)
  return data
}

export async function undoTransfer(txId) {
  const { data } = await api.post(`/review/transfers/${txId}/undo`)
  return data
}

// The file endpoint needs the auth header, so it goes through the axios client
// as a blob (an <img src> / <iframe src> could not send it).
export async function fetchReceiptBlob(taskId, { signal } = {}) {
  const { data } = await api.get(`/ai/receipts/${taskId}/file`, {
    responseType: 'blob',
    signal,
    timeout: 60000,
  })
  return data
}

// Trusted senders (Phase 22.5): how many pending model reads "Approve all" would approve, approving them, and the
// list of what trusted senders added without Review (with its undo).
// The ids are what the user is shown; approving sends them back, and the server refuses (409) if the set changed.
export async function getModelReads({ signal } = {}) {
  const { data } = await api.get('/review/model-reads', { signal })
  return data
}

// Phase 22.7: the same reads grouped by sender. Approving one group sends its key and its ids (409 if they moved).
export async function getModelReadGroups({ signal } = {}) {
  const { data } = await api.get('/review/model-reads/groups', { signal })
  return data
}

export async function approveModelReads(ids, group = null) {
  const { data } = await api.post('/review/model-reads/approve', group ? { ids, group } : { ids })
  return data
}

// Phase 22.19: merge many possible matches that have one candidate each. Ties and split targets come back as skipped.
export async function mergeMany(taskIds) {
  const { data } = await api.post('/review/merge-many', { task_ids: taskIds })
  return data
}

export async function listAutoAdded(days = 30, { signal } = {}) {
  const { data } = await api.get('/review/auto-added', { params: { days }, signal })
  return data
}

export async function undoAutoAdded(txId) {
  const { data } = await api.post(`/review/auto-added/${txId}/undo`)
  return data
}

// Phase 22.10: dismiss or discard many cards at once (at most 500). Each takes the path its own button takes;
// refused ones come back in `skipped` with a reason. Undo restores only what the server said could be.
export async function dismissMany(items) {
  const { data } = await api.post('/review/dismiss-many', { items })
  return data
}

export async function undismissMany(items) {
  const { data } = await api.post('/review/undismiss-many', { items })
  return data
}

// Phase 22.18: book many "Needs account" texts and mails to one account. `group` (a sender group key) says the owner
// confirmed that this sender's messages belong to the account. The result counts booked, flagged and failed.
// `alwaysUse` (Phase 22.21) also links that group's mail sender to the account, so later mail from it books by itself.
export async function assignMany(accountId, taskIds, group = null, alwaysUse = false) {
  const body = { account_id: accountId, task_ids: taskIds }
  if (group) body.from_sender_group = group
  if (group && alwaysUse) body.always_use = true
  const { data } = await api.post('/review/assign-many', body)
  return data
}
