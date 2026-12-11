import api from './client.js'

// Fixed deposits (Phase 19.2). The advice makes the deposit; Review asks only what the text rules could not settle.

export async function getDeposit(id) {
  const { data } = await api.get(`/deposits/${id}`)
  return data
}

// An advice that failed a check: the user checked (and maybe corrected) the amounts.
export async function confirmDeposit(id, fields) {
  const { data } = await api.post(`/deposits/${id}/confirm`, fields)
  return data
}

// What paid for the deposit: { transaction_id } (an existing debit) or { account_id } (no debit in Paisa).
export async function fundDeposit(id, payload) {
  const { data } = await api.post(`/deposits/${id}/fund`, payload)
  return data
}

export async function dismissDeposit(id) {
  await api.post(`/deposits/${id}/dismiss`)
}

// A credit that may be the deposit paying out: accept books the principal back as a transfer and the rest as interest.
export async function answerClosure(id, accept) {
  const { data } = await api.post(`/deposits/${id}/closure`, { accept })
  return data
}

export async function renewDeposit(id, payload) {
  const { data } = await api.post(`/deposits/${id}/renew`, payload)
  return data
}

export async function closeDeposit(id) {
  const { data } = await api.post(`/deposits/${id}/close`)
  return data
}

// "Process again" set the wrongly booked receipt expense aside; this brings it back.
export async function restoreReceiptExpense(taskId) {
  const { data } = await api.post(`/deposits/tasks/${taskId}/restore-expense`)
  return data
}

// A renewal advice, answered yes: the deposit it renews gets the new terms (no transfer, no new deposit).
export async function applyRenewal(id, targetId) {
  const { data } = await api.post(`/deposits/${id}/apply-renewal`, targetId ? { target_id: targetId } : {})
  return data
}

export async function undoRenewal(id) {
  const { data } = await api.post(`/deposits/${id}/undo-renew`)
  return data
}

export async function reopenDeposit(id) {
  const { data } = await api.post(`/deposits/${id}/reopen`)
  return data
}

// Look for the debit that paid for a waiting deposit again: { funded, reason, deposit }.
export async function findDebit(id) {
  const { data } = await api.post(`/deposits/${id}/find-debit`)
  return data
}
