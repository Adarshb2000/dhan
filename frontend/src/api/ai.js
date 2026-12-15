import api from './client.js'

// Uploads can be large and slow on mobile: no 15s default timeout.
export async function uploadReceipt(file, { onProgress, signal, paidInCash = false } = {}) {
  const form = new FormData()
  form.append('file', file, file.name)
  if (paidInCash) form.append('paid_in_cash', 'true') // the receipt goes to the Cash account
  const { data } = await api.post('/ai/receipt', form, {
    timeout: 0,
    signal,
    onUploadProgress: (event) => {
      if (onProgress && event.total) onProgress(Math.round((event.loaded / event.total) * 100))
    },
  })
  return data
}

export async function getAiTask(taskId, { signal } = {}) {
  const { data } = await api.get(`/ai/tasks/${taskId}`, { signal })
  return data
}

// Paste-an-SMS quick action: queues the text for the AI worker.
export async function enqueueSms({ sender, body }) {
  const { data } = await api.post('/ai/sms', {
    sender,
    body,
    received_at: new Date().toISOString(),
  })
  return data
}

// One page of tasks, newest first. stage and batch filter on the server; cursor is "created_at,id" of the last item
// of the page before.
export async function listAiTasks({ limit = 100, stage, batch, cursor, signal } = {}) {
  const params = { limit }
  if (stage) params.stage = stage
  if (batch) params.batch = batch
  if (cursor) params.cursor = cursor
  const { data } = await api.get('/ai/tasks', { params, signal })
  return data
}

// Counts per pipeline stage, overall and per batch (a mail import, a statement import, or a day of live mail).
export async function getAiSummary({ batches, signal } = {}) {
  const { data } = await api.get('/ai/tasks/summary', { params: batches ? { batches } : {}, signal })
  return data
}

export async function getAiStatus({ signal } = {}) {
  const { data } = await api.get('/ai/status', { signal })
  return data
}

export async function retryAiTask(taskId) {
  const { data } = await api.post(`/ai/tasks/${taskId}/retry`)
  return data
}

// Dismissed or "no transaction found": show it in Review, where the account is picked.
export async function sendAiTaskToReview(taskId) {
  const { data } = await api.post(`/ai/tasks/${taskId}/to-review`)
  return data
}

// A dismissed order or receipt mail: file it as an order mail, matched to its payment or waiting for it.
export async function findPaymentForTask(taskId) {
  const { data } = await api.post(`/ai/tasks/${taskId}/find-payment`)
  return data
}

// Run a finished SMS or email through the pipeline again from its stored input.
export async function reprocessAiTask(taskId) {
  const { data } = await api.post(`/ai/tasks/${taskId}/reprocess`)
  return data
}

// A receipt that was set aside as a card statement: read its text as a receipt after all.
export async function notStatementTask(taskId) {
  const { data } = await api.post(`/ai/tasks/${taskId}/not-statement`)
  return data
}

// A message recognised as a copy of an existing transaction: bring its own transaction back.
export async function undoDuplicateTask(taskId) {
  const { data } = await api.post(`/ai/tasks/${taskId}/undo-duplicate`)
  return data
}

// A message paired with another account's message as one transfer: take it back out.
export async function undoTransferTask(taskId) {
  const { data } = await api.post(`/ai/tasks/${taskId}/undo-transfer`)
  return data
}
