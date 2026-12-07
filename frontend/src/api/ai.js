import api from './client.js'

// Uploads can be large and slow on mobile: no 15s default timeout.
export async function uploadReceipt(file, { onProgress, signal } = {}) {
  const form = new FormData()
  form.append('file', file, file.name)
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
