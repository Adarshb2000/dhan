import axios from 'axios'

// Axios instance pointing at the backend through the /api prefix (Vite dev
// proxy in development, nginx in production).
const api = axios.create({
  baseURL: '/api',
  timeout: 15000,
})

const TOKEN_KEY = 'paisa_token'

let onUnauthorized = null

export function setUnauthorizedHandler(handler) {
  onUnauthorized = handler
}

// Connectivity signal for the offline banner: a request that never got an HTTP
// response (and was not cancelled) means the network is down; any response at
// all means it is up.
export const NETWORK_ERROR_EVENT = 'paisa:network-error'
export const NETWORK_OK_EVENT = 'paisa:network-ok'

api.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_KEY)
  if (token) {
    config.headers = config.headers || {}
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

api.interceptors.response.use(
  (response) => {
    window.dispatchEvent(new Event(NETWORK_OK_EVENT))
    return response
  },
  (error) => {
    if (error.response) {
      window.dispatchEvent(new Event(NETWORK_OK_EVENT))
    } else if (!axios.isCancel(error) && error.code !== 'ECONNABORTED') {
      window.dispatchEvent(new Event(NETWORK_ERROR_EVENT))
    }
    if (error.response?.status === 401) {
      onUnauthorized?.()
    }
    return Promise.reject(error)
  },
)

export default api
